"use strict";

const socket = io();
const state = {
  config: { mo2_path: "", csv_path: "", tts_engine: "voxcpm", language: "zh", installed_engines: [] },
  scanResult: null,
  selectedVanilla: new Set(),
  selectedLoose: new Set(),
  selectedBsa: new Set(),
  selectedDbvo: new Set(),
  selectedFx: new Set(),
  voiceItems: [],
  perFileSelections: {},   // canonical key (plugin/voice_type/stem) -> "skip" | "force"
  reviewViewFilter: "all", // "all" | "gen" | "filtered" | "skipped"
  processing: false,
  scanning: false,
  buildingList: false,
  maxUnlockedStepIdx: 0,
  engines: null,
  lastDoctor: null,
  profiles: { default: {}, profiles: {} },
  lastProgress: null,
  lastPhase: null,
  lastComplete: null,
  lastReviewSummary: null,
  lastPreviewSummary: null,
  lastResumeDetails: null,
  reviewOpenGroups: new Set(),
  openGroups: new Set(),
  previewItems: [],
  editingItem: null,
  voiceLabContext: null,
  lastAuditionOrig: "",
  lastAuditionGen: "",
  guideCollapsed: false,
  vdArchetypes: [],
  vdLibrary: [],
  vdCandidates: [],
  vdSelectedArchetype: "",
};

let I18N = { zh: {}, en: {} };
let CURRENT_LANG = "zh";
let CURRENT_THEME = "light";

function itemKey(it) {
  if (it.key) return it.key;
  const p = (it.plugin || "").trim().toLowerCase();
  const vt = (it.voice_type || "").trim().toLowerCase();
  const st = (it.stem || "").trim().toLowerCase();
  return (p || vt) ? `${p}/${vt}/${st}` : st;
}

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

// ---------- Theme & Onboarding Guide ----------
function applyTheme(theme) {
  CURRENT_THEME = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", CURRENT_THEME);
  const icon = document.getElementById("theme-icon");
  if (icon) icon.textContent = CURRENT_THEME === "dark" ? "☀" : "☾";
  try { localStorage.setItem("icv_theme", CURRENT_THEME); } catch {}
}

document.getElementById("theme-toggle").addEventListener("click", () => {
  applyTheme(CURRENT_THEME === "dark" ? "light" : "dark");
});

function syncGuideToggleLabel() {
  const cards = document.getElementById("onboarding-cards");
  const btn = document.getElementById("btn-toggle-guide");
  if (!cards || !btn) return;
  cards.classList.toggle("hidden", state.guideCollapsed);
  btn.textContent = t(state.guideCollapsed ? "guide.toggle_show" : "guide.toggle_hide");
}

document.getElementById("btn-toggle-guide").addEventListener("click", () => {
  state.guideCollapsed = !state.guideCollapsed;
  try { localStorage.setItem("icv_hide_guide", state.guideCollapsed ? "1" : "0"); } catch {}
  syncGuideToggleLabel();
});

// ---------- i18n ----------
async function loadI18n() {
  try {
    const res = await fetch("/i18n.json");
    I18N = await res.json();
  } catch (err) {
    console.error("Failed to load /i18n.json", err);
    I18N = { zh: {}, en: {} };
  }
}

function t(key, params = {}) {
  const dict = I18N[CURRENT_LANG] || I18N.zh || {};
  const fallback = I18N.zh || {};
  let s = dict[key];
  if (s === undefined) s = fallback[key];
  if (s === undefined) s = key;
  for (const [k, v] of Object.entries(params)) {
    s = s.split(`{${k}}`).join(String(v));
  }
  return s;
}

function applyI18n(root = document) {
  root.querySelectorAll("[data-i18n]").forEach(el => {
    const key = el.getAttribute("data-i18n");
    el.textContent = t(key);
  });
  root.querySelectorAll("[data-i18n-attr]").forEach(el => {
    const spec = el.getAttribute("data-i18n-attr");
    spec.split(";").forEach(pair => {
      const [attr, key] = pair.split(":");
      if (attr && key) el.setAttribute(attr.trim(), t(key.trim()));
    });
  });
  document.documentElement.lang = CURRENT_LANG === "en" ? "en" : "zh";
  syncGuideToggleLabel();
}

async function setLang(lang) {
  CURRENT_LANG = lang === "en" ? "en" : "zh";
  try { localStorage.setItem("lang", CURRENT_LANG); } catch {}
  applyI18n();
  refreshBatchPlan();
  rerenderDynamic();
  try {
    const cfg = { ...(state.config || {}), language: CURRENT_LANG };
    state.config = cfg;
    await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(cfg),
    });
  } catch {}
}

function rerenderDynamic() {
  const active = document.querySelector(".step.active");
  if (active) renderStepper(active.id);
  applyEngineAvailability();
  if (state.lastDoctor) renderDoctorBanner(state.lastDoctor);
  setScanLoading(state.scanning);
  setBuildListLoading(state.buildingList);
  if (state.scanResult) {
    renderStep2Banner();
    renderMods();
  }
  if (state.voiceItems && state.voiceItems.length) {
    renderVoiceList();
    updateReviewSummary();
  }
  if (state.previewItems && state.previewItems.length) {
    renderPreviewList();
    renderPreviewSummary();
  } else if (state.lastPreviewSummary) {
    renderPreviewSummary();
  }
  if (state.lastPhase) renderPhase(state.lastPhase);
  if (state.lastProgress) renderProgress(state.lastProgress);
  if (state.lastComplete) renderComplete(state.lastComplete);
  if (state.lastResumeDetails) renderResume(state.lastResumeDetails);
}

// ---------- Step Routing & Interactive Stepper ----------
const STEPS = [
  { id: "step-config", key: "stepper.configure" },
  { id: "step-mods", key: "stepper.select_mods" },
  { id: "step-review", key: "stepper.review_files" },
  { id: "step-process", key: "stepper.processing" },
  { id: "step-complete", key: "stepper.complete" },
];

function updateTopNavActive(stepId) {
  const isPreview = stepId === "step-preview";
  const isStudio = stepId === "step-studio";
  const isDesigner = stepId === "step-designer";
  const isWizard = !isPreview && !isStudio && !isDesigner;
  document.getElementById("nav-wizard").classList.toggle("active", isWizard);
  document.getElementById("btn-preview-output").classList.toggle("active", isPreview);
  document.getElementById("nav-studio").classList.toggle("active", isStudio);
  const designerTab = document.getElementById("nav-designer");
  if (designerTab) designerTab.classList.toggle("active", isDesigner);
  document.getElementById("wizard-stepper-wrap").classList.toggle("hidden", !isWizard);
}

function showStep(id) {
  if(id !== "step-preview" && typeof Director !== "undefined") Director.pause();
  document.querySelectorAll(".step").forEach(s => s.classList.remove("active"));
  const target = document.getElementById(id);
  if (target) target.classList.add("active");

  const idx = STEPS.findIndex(s => s.id === id);
  if (idx > state.maxUnlockedStepIdx && idx <= 2) {
    state.maxUnlockedStepIdx = idx;
  }
  updateTopNavActive(id);
  renderStepper(id);
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function renderStepper(activeId) {
  const nav = document.getElementById("stepper");
  nav.innerHTML = "";
  const activeIdx = STEPS.findIndex(s => s.id === activeId);

  STEPS.forEach((s, idx) => {
    if (idx > 0) {
      const sep = document.createElement("span");
      sep.className = "stepper-sep";
      sep.setAttribute("aria-hidden", "true");
      nav.appendChild(sep);
    }

    const item = document.createElement("button");
    item.type = "button";
    const isActive = s.id === activeId;
    const isDone = activeIdx > idx || (idx <= state.maxUnlockedStepIdx && !isActive && idx <= 2);
    const canJump = !state.processing && idx <= state.maxUnlockedStepIdx && idx <= 2 && !isActive;

    item.className = "stepper-item"
      + (isActive ? " active" : "")
      + (isDone ? " done" : "")
      + (canJump ? " clickable" : "");

    const num = document.createElement("span");
    num.className = "stepper-num";
    num.textContent = isDone ? "✓" : String(idx + 1);

    const label = document.createElement("span");
    label.textContent = t(s.key);

    item.append(num, label);
    if (canJump) {
      item.addEventListener("click", () => showStep(s.id));
    }
    nav.appendChild(item);
  });
}

document.getElementById("nav-wizard").addEventListener("click", () => {
  showStep(state.processing ? "step-process" : "step-config");
});
document.getElementById("nav-studio").addEventListener("click", async () => {
  await refreshVoiceDesignLibrary();
  const mo2 = document.getElementById("mo2-path").value.trim();
  const outEl = document.getElementById("studio-outdir");
  if (mo2 && !outEl.value.trim()) {
    outEl.value = `${mo2}\\mods\\VoiceStudio_Output`;
  }
  showStep("step-studio");
});
const navDesignerBtn = document.getElementById("nav-designer");
if (navDesignerBtn) {
  navDesignerBtn.addEventListener("click", async () => {
    await initVoiceDesigner();
    showStep("step-designer");
  });
}
const designerBackBtn = document.getElementById("btn-designer-back");
if (designerBackBtn) {
  designerBackBtn.addEventListener("click", () => showStep("step-config"));
}
const studioOpenDesignerBtn = document.getElementById("btn-studio-open-designer");
if (studioOpenDesignerBtn) {
  studioOpenDesignerBtn.addEventListener("click", async () => {
    await initVoiceDesigner();
    showStep("step-designer");
  });
}
document.getElementById("btn-studio-back").addEventListener("click", () => showStep("step-config"));
document.getElementById("btn-back-to-config").addEventListener("click", () => showStep("step-config"));
document.getElementById("btn-step2-back-bottom").addEventListener("click", () => showStep("step-config"));
document.getElementById("btn-complete-restart").addEventListener("click", () => showStep("step-config"));

// ---------- System Doctor ----------
function renderDoctorBanner(doc) {
  const banner = document.getElementById("doctor-banner");
  if (!banner || !doc) return;

  const gpuOk = !!(doc.gpu && doc.gpu.available);
  const gpuLabel = gpuOk
    ? t("doctor.gpu_ok", { name: doc.gpu.name, vram: (doc.gpu.vram_total_mb / 1024).toFixed(0) })
    : t("doctor.gpu_missing");

  const missingTools = Object.entries(doc.tools || {})
    .filter(([, ok]) => !ok)
    .map(([k]) => k);
  const toolsOk = missingTools.length === 0;
  const toolsLabel = toolsOk
    ? t("doctor.tools_ok")
    : t("doctor.tools_missing", { list: missingTools.join(", ") });

  const userFacingReady = Object.entries(doc.engines || {})
    .filter(([k, ok]) => ok && ["voxcpm", "indextts2", "cosyvoice3", "qwen"].includes(k))
    .map(([k]) => k);
  const engOk = userFacingReady.length > 0;
  const engLabel = engOk
    ? t("doctor.engines_ok", { count: userFacingReady.length, list: userFacingReady.join(", ") })
    : t("doctor.engines_missing");

  banner.innerHTML = "";
  const chips = document.createElement("div");
  chips.className = "doctor-chips";

  const makeChip = (okState, text) => {
    const chip = document.createElement("span");
    chip.className = `doctor-chip ${okState}`;
    const dot = document.createElement("span");
    dot.className = "status-dot";
    const span = document.createElement("span");
    span.textContent = text;
    chip.append(dot, span);
    return chip;
  };

  chips.append(
    makeChip(gpuOk ? "status-ok" : "status-warn", gpuLabel),
    makeChip(toolsOk ? "status-ok" : "status-bad", toolsLabel),
    makeChip(engOk ? "status-ok" : "status-warn", engLabel)
  );

  const refreshBtn = document.createElement("button");
  refreshBtn.type = "button";
  refreshBtn.className = "btn-ghost btn-sm";
  refreshBtn.textContent = `↻ ${t("doctor.refresh")}`;
  refreshBtn.addEventListener("click", () => runDoctor(true));

  banner.append(chips, refreshBtn);
  banner.classList.remove("hidden");

  // Sync compact health capsule in left navigation rail
  const railDot = document.getElementById("rail-doctor-dot");
  const railLabel = document.getElementById("rail-doctor-label");
  if (railDot) {
    railDot.className = "status-dot " + (!toolsOk ? "status-bad" : (gpuOk && engOk ? "status-ok" : "status-warn"));
  }
  if (railLabel) {
    const shortGpu = gpuOk
      ? String(doc.gpu.name || "CUDA").replace(/^NVIDIA\s+GeForce\s+/i, "").replace(/^NVIDIA\s+/i, "")
      : (CURRENT_LANG === "en" ? "No CUDA" : "无 CUDA");
    if (toolsOk && engOk) {
      railLabel.textContent = `${shortGpu} · ${userFacingReady.length} ${CURRENT_LANG === "en" ? "engines" : "引擎就绪"}`;
    } else if (!toolsOk) {
      railLabel.textContent = CURRENT_LANG === "en" ? `Missing ${missingTools.length} tool(s)` : `缺失 ${missingTools.length} 项工具`;
    } else {
      railLabel.textContent = CURRENT_LANG === "en" ? "No engine weights" : "未安装语音引擎";
    }
  }
}

async function runDoctor(forceToast = false) {
  try {
    const doc = await fetch("/api/doctor").then(r => r.json());
    state.lastDoctor = doc;
    renderDoctorBanner(doc);
    if (forceToast) showToast("🩺 " + t("doctor.tools_ok"));
  } catch (err) {
    console.warn("Doctor check skipped:", err);
  }
}

document.getElementById("nav-doctor").addEventListener("click", () => {
  showStep("step-config");
  runDoctor(true);
  const banner = document.getElementById("doctor-banner");
  if (banner) banner.scrollIntoView({ behavior: "smooth", block: "nearest" });
});

// ---------- Step 1: Configuration & Engine Cards ----------
async function loadConfig() {
  const res = await fetch("/api/config");
  state.config = await res.json();
  document.getElementById("mo2-path").value = state.config.mo2_path || "";
  document.getElementById("csv-path").value = state.config.csv_path || "";
  const eng = state.config.tts_engine || "voxcpm";
  document.getElementById("tts-engine").value = eng;
  document.getElementById("gpu-workers").value = String(Math.min(3,state.config.perf?.gpu_workers || 0));
  document.getElementById("batch-steps").value = String(state.config.perf?.batch_steps || 0);
  syncEngineCardsVisual(eng);
  checkResumeOnMo2PathReady();
}

async function saveConfig() {
  const body = {
    mo2_path: document.getElementById("mo2-path").value.trim(),
    csv_path: document.getElementById("csv-path").value.trim(),
    tts_engine: document.getElementById("tts-engine").value,
    perf: {...(state.config.perf || {}), ...batchOptions()},
    language: CURRENT_LANG,
  };
  state.config = body;
  await fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

async function loadVoiceProfiles() {
  const mo2 = document.getElementById("mo2-path").value.trim() || state.config.mo2_path;
  if (!mo2) return;
  try {
    const res = await fetch(`/api/profiles?mo2_path=${encodeURIComponent(mo2)}`);
    if (res.ok) state.profiles = await res.json();
  } catch {}
}

function setScanLoading(busy) {
  state.scanning = busy;
  const btn = document.getElementById("btn-scan");
  const spinner = document.getElementById("scan-spinner");
  const label = document.getElementById("btn-scan-label");
  if (btn) btn.disabled = busy;
  if (spinner) spinner.classList.toggle("hidden", !busy);
  if (label) label.textContent = t(busy ? "step1.btn_scanning" : "step1.btn_scan");
}

function setBuildListLoading(busy) {
  state.buildingList = busy;
  const btn = document.getElementById("btn-review");
  const spinner = document.getElementById("review-spinner");
  const label = document.getElementById("btn-review-label");
  if (btn) btn.disabled = busy;
  if (spinner) spinner.classList.toggle("hidden", !busy);
  if (label) label.textContent = t(busy ? "step2.btn_building" : "step2.btn_review");
}

document.getElementById("btn-scan").addEventListener("click", async () => {
  await saveConfig();
  if (!state.config.mo2_path) {
    showToast("⚠ " + t("preview.alert_mo2_first"));
    document.getElementById("mo2-path").focus();
    return;
  }
  setScanLoading(true);
  await loadVoiceProfiles();
  socket.emit("start_scan", state.config);
});

async function detectMo2Instances(silent = false) {
  const host = document.getElementById("mo2-detected-list");
  const btn = document.getElementById("btn-detect-mo2");
  if (!host) return;
  if (btn) btn.disabled = true;
  try {
    const res = await fetch("/api/detect_mo2");
    const data = await res.json();
    const list = (res.ok && data.ok && Array.isArray(data.instances)) ? data.instances : [];
    host.innerHTML = "";
    if (!list.length) {
      host.classList.add("hidden");
      if (!silent) showToast("未自动检测到 MO2 实例，请手动粘贴包含 ModOrganizer.ini 的目录。");
      return;
    }
    list.forEach(inst => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "mo2-detect-chip";
      chip.textContent = `📂 ${inst.path} (${inst.mod_count} mods)`;
      chip.addEventListener("click", async () => {
        document.getElementById("mo2-path").value = inst.path;
        await saveConfig();
        checkResumeOnMo2PathReady();
        showToast(`✅ 已选中 MO2：${inst.path}`, 2600);
      });
      host.appendChild(chip);
    });
    host.classList.remove("hidden");
    const inputEl = document.getElementById("mo2-path");
    if (!inputEl.value.trim() && list.length === 1) {
      inputEl.value = list[0].path;
      await saveConfig();
      checkResumeOnMo2PathReady();
    }
  } catch (err) {
    if (!silent) showToast(`自动检测失败: ${err}`);
  } finally {
    if (btn) btn.disabled = false;
  }
}

const detectMo2Btn = document.getElementById("btn-detect-mo2");
if (detectMo2Btn) {
  detectMo2Btn.addEventListener("click", () => detectMo2Instances(false));
}

function batchOptions() {
  return {
    gpu_workers: Number(document.getElementById("gpu-workers").value),
    batch_steps: Number(document.getElementById("batch-steps").value)
  };
}

function describeBatch(plan, preview = false) {
  const zh = CURRENT_LANG === "zh";
  const info = [zh ? plan.workers+" 进程" : plan.workers+" worker(s)"];
  if (plan.steps) info.push((plan.step_options?.join("/") || plan.steps)+(zh ? " 步" : " steps"));
  if (preview && plan.estimated_seconds && plan.reason !== "low") {
    const mins = (plan.estimated_seconds/60).toFixed(1);
    info.push(zh ? "约 "+mins+" 分钟" : "~"+mins+" min");
  }
  if (plan.free_mib != null) info.push((plan.free_mib/1024).toFixed(1)+(zh ? " GiB 可用" : " GiB free"));
  const reasons = {
    unknown: zh ? "无法读取显存" : "VRAM unknown",
    measured: zh ? "按本机实测选择" : "Based on local benchmarks",
    low: zh ? "低于单进程建议余量，请先释放显存" : "Below the recommended minimum. Free GPU memory first",
    limited: zh ? "已按显存或任务数降低并发" : "Limited by free VRAM or queue size",
    single_engine: zh ? "此组合仅支持单进程" : "Single worker only"
  };
  if (reasons[plan.reason]) info.push(reasons[plan.reason]);
  return info.join(" · ");
}

let batchRequest = 0;
let batchTimer;
function refreshBatchPlan() {
  const seq = ++batchRequest;
  clearTimeout(batchTimer);
  batchTimer = setTimeout(() => fetchBatchPlan(seq), 80);
}
async function fetchBatchPlan(seq) {
  const engine = document.getElementById("tts-engine").value;
  const box = document.getElementById("batch-plan");
  document.getElementById("batch-step-field").hidden = engine !== "voxcpm";
  document.getElementById("gpu-workers").disabled = !["voxcpm","cosyvoice3"].includes(engine);
  const opts = batchOptions();
  const query = new URLSearchParams({engine,workers:opts.gpu_workers,steps:opts.batch_steps});
  const zh = CURRENT_LANG === "zh";
  try {
    const res = await fetch("/api/batch-plan?"+query);
    if (!res.ok) throw new Error();
    const plan = await res.json();
    if (seq !== batchRequest) return;
    box.dataset.warning = String(plan.reason === "low");
    box.textContent = (zh ? "以 36 句估算 · " : "36-line preview · ") + describeBatch(plan, true)
      + (zh ? "。开工时按实际队列与可用显存重新计算。" : ". Rechecked at batch start.");
  } catch {
    if (seq === batchRequest) box.textContent = zh ? "启动时计算并发数" : "Worker count will be checked at startup";
  }
}

function syncEngineCardsVisual(selectedValue) {
  refreshBatchPlan();
  document.querySelectorAll("#engine-cards .engine-card").forEach(card => {
    const val = card.dataset.engine;
    const isSel = val === selectedValue;
    card.classList.toggle("selected", isSel);
    card.setAttribute("aria-checked", isSel ? "true" : "false");
  });
}

async function selectEngine(engineVal) {
  if (state.engines && !state.engines[engineVal]) {
    showToast(t("step1.engine_disabled_tooltip"));
    return;
  }
  const select = document.getElementById("tts-engine");
  select.value = engineVal;
  syncEngineCardsVisual(engineVal);
  await saveConfig();
  if (state.processing) showToast(t("toast.engine_switch_pending"));
}

document.querySelectorAll("#engine-cards .engine-card").forEach(card => {
  card.addEventListener("click", () => selectEngine(card.dataset.engine));
  card.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      selectEngine(card.dataset.engine);
    }
  });
});

for (const id of ["gpu-workers", "batch-steps"]) {
  document.getElementById(id).addEventListener("change", () => {
    refreshBatchPlan();
    saveConfig();
  });
}
document.getElementById("tts-engine").addEventListener("change", async (e) => {
  syncEngineCardsVisual(e.target.value);
  await saveConfig();
  if (state.processing) showToast(t("toast.engine_switch_pending"));
});

async function loadEngines() {
  try {
    const res = await fetch("/api/engines?detail=1");
    const detail = await res.json();
    state.engineDetail = detail;
    state.engines = {};
    for (const [name, s] of Object.entries(detail)) state.engines[name] = !!(s.venv && s.weights);
  } catch {
    state.engineDetail = null;
    state.engines = { voxcpm: true, indextts2: true, cosyvoice3: true, qwen: true };
  }
  applyEngineAvailability();
}

function applyEngineAvailability() {
  if (!state.engines) return;
  const select = document.getElementById("tts-engine");
  const tooltip = t("step1.engine_disabled_tooltip");
  let firstInstalledValue = null;

  for (const opt of select.options) {
    const installed = !!state.engines[opt.value];
    opt.disabled = !installed;
    if (installed) {
      opt.removeAttribute("title");
      if (firstInstalledValue === null) firstInstalledValue = opt.value;
    } else {
      opt.setAttribute("title", tooltip);
    }
  }

  document.querySelectorAll("#engine-cards .engine-card").forEach(card => {
    const val = card.dataset.engine;
    const installed = !!state.engines[val];
    // Say which half is missing: weights on disk + a failed venv build used to
    // read as a plain "not installed", which looked like a detection bug.
    const d = state.engineDetail && state.engineDetail[val];
    let missKey = "not_installed";
    if (d && d.weights && !d.venv) missKey = "env_missing";
    else if (d && d.venv && !d.weights) missKey = "weights_missing";

    card.classList.toggle("disabled", !installed);
    if (!installed) card.setAttribute("title", missKey === "not_installed" ? tooltip : t(`engine.tooltip.${missKey}`));
    else card.removeAttribute("title");

    const statusEl = card.querySelector(`[data-engine-status="${val}"]`);
    if (statusEl) {
      statusEl.textContent = installed ? `● ${t("engine.status.ready")}` : `○ ${t(`engine.status.${missKey}`)}`;
      statusEl.className = "engine-status " + (installed ? "ready" : "missing");
    }
  });

  if (!state.engines[select.value]) {
    if (firstInstalledValue) {
      select.value = firstInstalledValue;
    } else {
      select.value = "voxcpm";
      showToast(t("step1.engine_fallback_warning"));
    }
    saveConfig().catch(() => {});
  }
  syncEngineCardsVisual(select.value);
}

function showToast(message, timeoutMs = 4200) {
  let host = document.getElementById("toast-host");
  if (!host) {
    host = document.createElement("div");
    host.id = "toast-host";
    document.body.appendChild(host);
  }
  const toast = document.createElement("div");
  toast.className = "toast";
  toast.textContent = message;
  host.appendChild(toast);
  void toast.offsetHeight;
  toast.classList.add("visible");
  setTimeout(() => {
    toast.classList.remove("visible");
    setTimeout(() => toast.remove(), 350);
  }, timeoutMs);
}

document.querySelectorAll("#lang-toggle button").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#lang-toggle button").forEach(b =>
      b.classList.toggle("active", b === btn));
    setLang(btn.dataset.lang);
  });
});

// ---------- Step 2: Mod Selection ----------
function renderStep2Banner() {
  const banner = document.getElementById("step2-mode-banner");
  if (!banner || !state.scanResult) return;
  if (state.scanResult.esp_mode) {
    banner.textContent = "✨ " + t("step2.esp_mode_banner");
    banner.className = "banner banner-emerald";
  } else {
    banner.textContent = t("step2.intro");
    banner.className = "banner banner-indigo";
  }
}

socket.on("scan_result", (payload) => {
  setScanLoading(false);
  state.scanResult = payload;
  state.selectedLoose.clear();
  state.selectedBsa.clear();
  state.selectedVanilla.clear();
  state.selectedDbvo.clear();
  state.selectedFx.clear();

  // Safe default selection: never blindly pre-select 50+ mods (18k+ lines)!
  // Only auto-select when the MO2 instance has <= 3 translated loose mods.
  const translatedLoose = (payload.loose_audio_mods || []).filter(
    m => m.coverage_covered > 0 && (m.voiced_count || 0) < m.coverage_covered
  );
  if (translatedLoose.length > 0 && translatedLoose.length <= 3) {
    translatedLoose.forEach(m => state.selectedLoose.add(m.name));
  }

  renderStep2Banner();
  renderMods();
  state.maxUnlockedStepIdx = Math.max(state.maxUnlockedStepIdx, 1);
  showStep("step-mods");
});

const GROUP_SELECTION_SETS = {
  vanilla: () => state.selectedVanilla,
  loose: () => state.selectedLoose,
  bsa: () => state.selectedBsa,
  dbvo: () => state.selectedDbvo,
  fx: () => state.selectedFx,
};

function renderMods() {
  const data = state.scanResult;
  if (!data) return;

  ["vanilla", "loose", "bsa", "dbvo", "fx"].forEach(g => {
    const el = document.getElementById(`group-${g}`);
    if (el) el.innerHTML = "";
  });

  const appendOrEmpty = (containerId, list, builder) => {
    const el = document.getElementById(containerId);
    if (!list || list.length === 0) {
      const hint = document.createElement("div");
      hint.className = "empty-hint";
      hint.style.padding = "1rem";
      hint.textContent = t("step2.empty_group");
      el.appendChild(hint);
      return;
    }
    list.forEach(item => el.appendChild(builder(item)));
  };

  // Smart sort loose mods: unvoiced/partially-voiced translated first, then completed, then untranslated
  const sortedLoose = [...(data.loose_audio_mods || [])].sort((a, b) => {
    const aHasCn = a.coverage_covered > 0 ? 1 : 0;
    const bHasCn = b.coverage_covered > 0 ? 1 : 0;
    if (aHasCn !== bHasCn) return bHasCn - aHasCn;
    const aDone = aHasCn && (a.voiced_count || 0) >= a.coverage_covered ? 1 : 0;
    const bDone = bHasCn && (b.voiced_count || 0) >= b.coverage_covered ? 1 : 0;
    if (aDone !== bDone) return aDone - bDone;
    return (b.coverage_covered || b.voice_count || 0) - (a.coverage_covered || a.voice_count || 0);
  });

  appendOrEmpty("group-loose", sortedLoose, m =>
    modRow(m, "loose", state.selectedLoose, state.selectedLoose.has(m.name))
  );
  appendOrEmpty("group-bsa", data.bsa_only_mods, m =>
    modRow(m, "bsa", state.selectedBsa, state.selectedBsa.has(m.name))
  );
  appendOrEmpty("group-vanilla", data.vanilla_bsas, v =>
    modRowSimple(v.name, v.name, "vanilla", state.selectedVanilla, state.selectedVanilla.has(v.name), true, 4000)
  );

  const dbvoList = data.dbvo_mods || [];
  document.getElementById("details-dbvo").classList.toggle("hidden", dbvoList.length === 0);
  dbvoList.forEach(m => {
    document.getElementById("group-dbvo").appendChild(
      modRowSimple(`${m.name} (${m.voice_count} DBVO)`, m.name, "dbvo", state.selectedDbvo, state.selectedDbvo.has(m.name), true, m.voice_count)
    );
  });

  const fxList = data.fx_mods || [];
  document.getElementById("details-fx").classList.toggle("hidden", fxList.length === 0);
  fxList.forEach(m => {
    document.getElementById("group-fx").appendChild(
      modRowSimple(`${m.name} (${m.voice_count} FX)`, m.name, "fx", state.selectedFx, state.selectedFx.has(m.name), true, m.voice_count)
    );
  });

  applyModSearchAndFilter();
  updateAllGroupStats();
}

function modRow(mod, group, selectionSet, isChecked) {
  const labelWrap = document.createElement("label");
  labelWrap.className = "mod-row";
  labelWrap.dataset.group = group;
  labelWrap.dataset.modName = mod.name;
  labelWrap.dataset.hasCn = (mod.coverage_covered > 0 || mod.coverage_total === 0) ? "1" : "0";
  labelWrap.dataset.estVoices = String(mod.coverage_covered || mod.voice_count || 0);

  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.checked = isChecked;
  cb.addEventListener("change", () => {
    if (cb.checked) selectionSet.add(mod.name);
    else selectionSet.delete(mod.name);
    updateAllGroupStats();
  });

  const name = document.createElement("span");
  name.className = "mod-name";
  name.textContent = mod.name;

  const count = document.createElement("span");
  count.className = "mod-count";
  count.textContent = mod.voice_count
    ? t("step2.count.voices", { n: mod.voice_count })
    : t("step2.count.bsa", { n: mod.bsa_count });

  const cov = document.createElement("span");
  cov.className = "coverage-badge";
  if (mod.coverage_total === 0) {
    cov.textContent = "BSA";
  } else if (mod.coverage_percent >= 80) {
    cov.classList.add("coverage-good");
    cov.textContent = `${mod.coverage_covered}/${mod.coverage_total} CN`;
  } else if (mod.coverage_percent >= 30) {
    cov.classList.add("coverage-warn");
    cov.textContent = `${mod.coverage_covered}/${mod.coverage_total} CN`;
  } else {
    cov.classList.add("coverage-bad");
    cov.textContent = `${mod.coverage_covered}/${mod.coverage_total} CN`;
  }

  labelWrap.append(cb, name, count);

  // Voiced progress badge (shows already-dubbed status per mod)
  if (mod.voiced_count > 0 && mod.coverage_covered > 0) {
    const vb = document.createElement("span");
    const fullyVoiced = mod.voiced_count >= mod.coverage_covered;
    vb.className = "voiced-badge" + (fullyVoiced ? "" : " partial");
    vb.textContent = fullyVoiced
      ? `✓ 已配音 (${mod.voiced_count})`
      : `已配 ${mod.voiced_count}/${mod.coverage_covered}`;
    labelWrap.appendChild(vb);
  }

  labelWrap.appendChild(cov);

  // 1-click single-mod quick dubbing flow
  if (group === "loose" && mod.coverage_covered > 0) {
    const quickBtn = document.createElement("button");
    quickBtn.type = "button";
    quickBtn.className = "btn-quick-mod";
    quickBtn.textContent = t("step2.btn_quick_mod");
    quickBtn.title = "清空其它勾选，仅选此模组并直接进入审阅调音";
    quickBtn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      state.selectedLoose.clear();
      state.selectedBsa.clear();
      state.selectedVanilla.clear();
      state.selectedDbvo.clear();
      state.selectedFx.clear();
      state.selectedLoose.add(mod.name);
      renderMods();
      emitBuildVoiceList();
    });
    labelWrap.appendChild(quickBtn);
  }
  return labelWrap;
}

function modRowSimple(displayLabel, rawName, group, selectionSet, checked = false, hasCn = true, estVoices = 0) {
  const labelWrap = document.createElement("label");
  labelWrap.className = "mod-row";
  labelWrap.dataset.group = group;
  labelWrap.dataset.modName = rawName;
  labelWrap.dataset.hasCn = hasCn ? "1" : "0";
  labelWrap.dataset.estVoices = String(estVoices || 0);

  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.checked = checked;
  cb.addEventListener("change", () => {
    if (cb.checked) selectionSet.add(rawName);
    else selectionSet.delete(rawName);
    updateAllGroupStats();
  });

  const label = document.createElement("span");
  label.className = "mod-name";
  label.textContent = displayLabel;

  labelWrap.append(cb, label);
  return labelWrap;
}

function setGroupSelection(group, selected) {
  const container = document.getElementById(`group-${group}`);
  if (!container) return;
  const selectionSet = GROUP_SELECTION_SETS[group]();
  container.querySelectorAll(".mod-row").forEach(row => {
    if (row.style.display === "none") return;
    const cb = row.querySelector("input[type=checkbox]");
    const modName = row.dataset.modName;
    if (cb && cb.checked !== selected) {
      cb.checked = selected;
      if (selected) selectionSet.add(modName);
      else selectionSet.delete(modName);
    }
  });
  updateAllGroupStats();
}

function updateGroupStats(group) {
  const container = document.getElementById(`group-${group}`);
  if (!container) return;
  const rows = container.querySelectorAll(".mod-row");
  let visible = 0;
  let selected = 0;
  rows.forEach(row => {
    if (row.style.display === "none") return;
    visible += 1;
    const cb = row.querySelector("input[type=checkbox]");
    if (cb && cb.checked) selected += 1;
  });
  const total = rows.length;
  const stats = document.querySelector(`.group-stats[data-group="${group}"]`);
  if (stats) {
    stats.textContent = total === visible
      ? t("step2.stats.selected_total", { selected, total })
      : t("step2.stats.selected_partial", { selected, visible, total });
  }
}

let estimateSerial = 0;
function updateModOverviewKpis() {
  const seq = ++estimateSerial;
  const totalMods =
    state.selectedLoose.size +
    state.selectedBsa.size +
    state.selectedDbvo.size +
    state.selectedFx.size +
    state.selectedVanilla.size;

  let estVoices = 0;
  document.querySelectorAll("#step-mods .mod-row").forEach(row => {
    const cb = row.querySelector("input[type=checkbox]");
    if (cb && cb.checked) {
      estVoices += parseInt(row.dataset.estVoices || "0", 10) || 0;
    }
  });

  const modsEl = document.getElementById("mod-kpi-selected");
  const voicesEl = document.getElementById("mod-kpi-voices");
  const etaEl = document.getElementById("mod-kpi-eta");
  if (modsEl) modsEl.textContent = String(totalMods);
  if (voicesEl) voicesEl.textContent = state.selectedBsa.size || state.selectedVanilla.size
    ? `${estVoices}+`
    : String(estVoices);
  if (etaEl) {
    if (estVoices <= 0) {
      etaEl.textContent = "—";
    } else {
      etaEl.textContent = CURRENT_LANG==="zh"?"待实测":"Learning";
      clearTimeout(state.estimateTimer);
      state.estimateTimer=setTimeout(async()=>{
        try{
          const res=await fetch("/api/estimate?count="+estVoices).then(r=>r.json());
          if(seq!==estimateSerial || !res.seconds)return;
          const mins=Math.max(1,Math.ceil(res.seconds/60));
          etaEl.textContent=mins>=60?"~"+(mins/60).toFixed(1)+"h":"~"+mins+" min";
        }catch{}
      },200);
    }
  }
}

function updateAllGroupStats() {
  ["vanilla", "loose", "bsa", "dbvo", "fx"].forEach(updateGroupStats);
  updateModOverviewKpis();
}

function applyModSearchAndFilter() {
  const q = (document.getElementById("mod-search").value || "").toLowerCase().trim();
  const onlyTranslated = document.getElementById("mod-only-translated").checked;
  document.querySelectorAll("#step-mods .mod-row").forEach(row => {
    const nameMatch = !q || row.querySelector(".mod-name").textContent.toLowerCase().includes(q);
    const cnMatch = !onlyTranslated || row.dataset.hasCn === "1";
    row.style.display = (nameMatch && cnMatch) ? "" : "none";
  });
  updateAllGroupStats();
}

document.querySelectorAll(".btn-select-all").forEach(btn => {
  btn.addEventListener("click", () => setGroupSelection(btn.dataset.group, true));
});
document.querySelectorAll(".btn-deselect-all").forEach(btn => {
  btn.addEventListener("click", () => setGroupSelection(btn.dataset.group, false));
});

document.getElementById("mod-search").addEventListener("input", applyModSearchAndFilter);
document.getElementById("mod-only-translated").addEventListener("change", applyModSearchAndFilter);

function emitBuildVoiceList() {
  setBuildListLoading(true);
  socket.emit("build_voice_list", {
    mo2_path: state.config.mo2_path,
    csv_path: state.config.csv_path,
    selected_mod_names: Array.from(state.selectedLoose),
    selected_vanilla_bsas: Array.from(state.selectedVanilla),
    selected_bsa_mod_names: Array.from(state.selectedBsa),
    selected_dbvo_mod_names: Array.from(state.selectedDbvo),
    selected_fx_mod_names: Array.from(state.selectedFx),
  });
}

document.getElementById("btn-review").addEventListener("click", emitBuildVoiceList);

// ---------- Step 3: Voice Review & Voice Lab ----------
socket.on("voice_list", async ({ items }) => {
  setBuildListLoading(false);
  await loadVoiceProfiles();
  state.voiceItems = items || [];
  state.perFileSelections = {};
  state.voiceItems.forEach(it => {
    const k = itemKey(it);
    if (it.skipped) state.perFileSelections[k] = "skip";
    else if (it.force_generate) state.perFileSelections[k] = "force";
  });
  // Auto-open the first plugin if count is manageable so the user immediately sees lines
  if (state.reviewOpenGroups.size === 0 && state.voiceItems.length > 0 && state.voiceItems.length <= 250) {
    state.reviewOpenGroups.add(state.voiceItems[0].plugin);
  }
  renderVoiceList();
  updateReviewSummary();
  state.maxUnlockedStepIdx = Math.max(state.maxUnlockedStepIdx, 2);
  showStep("step-review");
});

document.getElementById("btn-open-special").addEventListener("click", () => {
  socket.emit("open_filter_csv", { kind: "special" });
});
document.getElementById("btn-open-whitelist").addEventListener("click", () => {
  socket.emit("open_filter_csv", { kind: "whitelist" });
});
document.getElementById("btn-refresh-filter").addEventListener("click", emitBuildVoiceList);

socket.on("filter_csv_opened", ({ ok, kind, message }) => {
  if (!ok) showToast(t("error.open_filter_csv", { kind, message }));
});

function itemEffectiveStatus(it) {
  const verdict = state.perFileSelections[itemKey(it)];
  if (verdict === "skip") return "skipped";
  if (verdict === "force" || it.whitelisted) return "gen";
  if (it.filter_skipped) return "filtered";
  return "gen";
}

function filteredVoiceItems() {
  const q = (document.getElementById("review-search").value || "").toLowerCase().trim();
  const vf = state.reviewViewFilter;
  return state.voiceItems.filter(it => {
    if (vf !== "all" && itemEffectiveStatus(it) !== vf) return false;
    if (!q) return true;
    return (
      it.stem.toLowerCase().includes(q) ||
      it.voice_type.toLowerCase().includes(q) ||
      it.plugin.toLowerCase().includes(q) ||
      (it.chinese_text || "").toLowerCase().includes(q)
    );
  });
}

document.querySelectorAll("#review-filter-pills .pill-tab").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#review-filter-pills .pill-tab").forEach(b => b.classList.toggle("active", b === btn));
    state.reviewViewFilter = btn.dataset.filter || "all";
    renderVoiceList();
  });
});

document.getElementById("btn-review-expand").addEventListener("click", () => {
  document.querySelectorAll("#voice-list details").forEach(d => { d.open = true; });
});
document.getElementById("btn-review-collapse").addEventListener("click", () => {
  state.reviewOpenGroups.clear();
  document.querySelectorAll("#voice-list details").forEach(d => { d.open = false; });
});

function updateReviewSummary() {
  const items = state.voiceItems;
  let userSkipped = 0, filterSkipped = 0, toGen = 0;
  for (const i of items) {
    const st = itemEffectiveStatus(i);
    if (st === "skipped") userSkipped++;
    else if (st === "filtered") filterSkipped++;
    else toGen++;
  }
  const total = items.length;
  state.lastReviewSummary = { toGen, userSkip: userSkipped, filterSkip: filterSkipped, total };

  document.getElementById("kpi-review-gen").textContent = String(toGen);
  document.getElementById("kpi-review-skip").textContent = String(userSkipped);
  document.getElementById("kpi-review-filter").textContent = String(filterSkipped);
  document.getElementById("kpi-review-total").textContent = String(total);

  document.getElementById("review-summary").textContent =
    t("step3.summary", { toGen, userSkip: userSkipped, filterSkip: filterSkipped, total });
  document.getElementById("filter-summary").textContent =
    filterSkipped ? t("step3.filter_summary", { n: filterSkipped }) : "";
}

const VIRTUAL_WHEEL_DAMPING = 0.45;
function attachDampedWheel(container) {
  if (container._dampedWheelAttached) return;
  container._dampedWheelAttached = true;
  container.addEventListener("wheel", (e) => {
    if (e.ctrlKey || e.shiftKey || e.altKey || e.metaKey || e.deltaMode !== 0) return;
    if (container.scrollHeight <= container.clientHeight) return;
    const atTop = container.scrollTop <= 0;
    const atBottom = container.scrollTop + container.clientHeight >= container.scrollHeight - 1;
    if ((e.deltaY < 0 && atTop) || (e.deltaY > 0 && atBottom)) return;
    e.preventDefault();
    container.scrollTop += e.deltaY * VIRTUAL_WHEEL_DAMPING;
  }, { passive: false });
}

function groupItemsByPluginVT(items) {
  const byPlugin = new Map();
  for (const it of items) {
    if (!byPlugin.has(it.plugin)) byPlugin.set(it.plugin, new Map());
    const byVT = byPlugin.get(it.plugin);
    if (!byVT.has(it.voice_type)) byVT.set(it.voice_type, []);
    byVT.get(it.voice_type).push(it);
  }
  return byPlugin;
}

function _groupCounts(items) {
  let userSkip = 0, filterSkip = 0, forced = 0, gen = 0;
  for (const it of items) {
    const verdict = state.perFileSelections[itemKey(it)];
    if (verdict === "skip") { userSkip++; continue; }
    if (verdict === "force" || it.whitelisted) { forced++; gen++; continue; }
    if (it.filter_skipped) { filterSkip++; continue; }
    gen++;
  }
  return { gen, userSkip, filterSkip, forced, total: items.length };
}

function renderVoiceList() {
  const container = document.getElementById("voice-list");
  container.innerHTML = "";

  const items = filteredVoiceItems();
  const isFiltering = state.reviewViewFilter !== "all" || !!document.getElementById("review-search").value.trim();
  const grouped = groupItemsByPluginVT(items);

  if (grouped.size === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-hint";
    empty.textContent = t("step3.no_match");
    container.appendChild(empty);
    return;
  }

  const sortedPlugins = [...grouped.keys()].sort((a, b) => a.localeCompare(b));
  for (const plugin of sortedPlugins) {
    const byVT = grouped.get(plugin);
    const allInPlugin = [];
    for (const arr of byVT.values()) allInPlugin.push(...arr);
    const pCounts = _groupCounts(allInPlugin);

    const pluginEl = document.createElement("details");
    pluginEl.className = "group-plugin";
    pluginEl._items = allInPlugin;
    pluginEl._numVTs = byVT.size;
    pluginEl.open = isFiltering || state.reviewOpenGroups.has(plugin);
    pluginEl.addEventListener("toggle", () => {
      if (pluginEl.open) state.reviewOpenGroups.add(plugin);
      else state.reviewOpenGroups.delete(plugin);
    });

    const pluginSummary = document.createElement("summary");
    pluginSummary.innerHTML =
      `<span class="group-name">📁 ${escapeHtml(plugin)}</span>` +
      `<span class="group-count">${escapeHtml(t("step3.group.plugin_summary", {
        files: allInPlugin.length,
        types: byVT.size,
        gen: pCounts.gen,
        userSkip: pCounts.userSkip,
        filterSkip: pCounts.filterSkip,
      }))}</span>`;
    pluginEl.appendChild(pluginSummary);

    const sortedVTs = [...byVT.keys()].sort((a, b) => a.localeCompare(b));
    for (const vt of sortedVTs) {
      const vtItems = byVT.get(vt);
      const vCounts = _groupCounts(vtItems);
      const vtKey = `${plugin}//${vt}`;
      const hasCustomProf = !!(state.profiles.profiles && state.profiles.profiles[`${plugin.toLowerCase()}/${vt.toLowerCase()}`]);

      const vtEl = document.createElement("details");
      vtEl.className = "group-voicetype";
      vtEl._items = vtItems;
      vtEl.open = isFiltering || state.reviewOpenGroups.has(vtKey);
      vtEl.addEventListener("toggle", () => {
        if (vtEl.open) state.reviewOpenGroups.add(vtKey);
        else state.reviewOpenGroups.delete(vtKey);
      });

      const vtSummary = document.createElement("summary");
      const customPill = hasCustomProf
        ? ` <span class="pill pill-indigo">✨ ${escapeHtml(t("step3.badge.customized"))}</span>`
        : "";
      vtSummary.innerHTML =
        `<span class="group-name">${escapeHtml(vt)}${customPill}</span>` +
        `<span class="group-count">${escapeHtml(t("step3.group.vt_summary", {
          files: vtItems.length,
          gen: vCounts.gen,
          userSkip: vCounts.userSkip,
          filterSkip: vCounts.filterSkip,
        }))}</span>`;

      const labBtn = document.createElement("button");
      labBtn.type = "button";
      labBtn.className = "btn-secondary group-action group-action-tune";
      labBtn.textContent = "🎛️ " + t("step3.btn_voicelab");
      labBtn.addEventListener("click", (e) => {
        e.preventDefault(); e.stopPropagation();
        openVoiceLab({ isDefault: false, plugin, voice_type: vt, items: vtItems });
      });

      const skipAll = document.createElement("button");
      skipAll.type = "button";
      skipAll.className = "btn-ghost group-action";
      skipAll.textContent = t("step3.btn_skip_all");
      skipAll.title = t("step3.btn_skip_all_tooltip");
      skipAll.addEventListener("click", (e) => {
        e.preventDefault(); e.stopPropagation();
        bulkSetReviewVerdict(vtItems, "skip");
      });

      const unskipAll = document.createElement("button");
      unskipAll.type = "button";
      unskipAll.className = "btn-ghost group-action";
      unskipAll.textContent = t("step3.btn_unskip_all");
      unskipAll.addEventListener("click", (e) => {
        e.preventDefault(); e.stopPropagation();
        bulkSetReviewVerdict(vtItems, "default");
      });

      vtSummary.append(labBtn, skipAll, unskipAll);
      vtEl.appendChild(vtSummary);

      const list = document.createElement("div");
      list.className = "group-rows";
      vtItems.sort((a, b) => a.stem.localeCompare(b.stem));

      // Lazy DOM rendering: only mount rows when the speaker accordion is opened
      const renderVoiceGroupRows = () => {
        if (list.dataset.rendered === "1") return;
        list.dataset.rendered = "1";
        const frag = document.createDocumentFragment();
        for (const it of vtItems) frag.appendChild(buildVoiceRow(it));
        list.appendChild(frag);
      };
      if (vtEl.open) renderVoiceGroupRows();
      vtEl.addEventListener("toggle", () => {
        if (vtEl.open) renderVoiceGroupRows();
      });

      vtEl.appendChild(list);
      pluginEl.appendChild(vtEl);
    }
    container.appendChild(pluginEl);
  }
  attachDampedWheel(container);
}

// The server keeps saved verdicts it is not told about, so removing one has to be sent.
function clearVerdict(k) {
  state.perFileSelections[k] = "clear";
}

function bulkSetReviewVerdict(items, verdict) {
  for (const it of items) {
    const k = itemKey(it);
    if (verdict === "default") clearVerdict(k);
    else state.perFileSelections[k] = verdict;
    const row = document.querySelector(`#voice-list .voice-row[data-key="${CSS.escape(k)}"]`);
    if (row) {
      const cb = row.querySelector("input[type=checkbox]");
      if (cb) cb.checked = verdict === "skip";
      row.classList.toggle("skipped", verdict === "skip");
      row.classList.toggle("forced", verdict === "force");
    }
  }
  refreshGroupCounts();
  updateReviewSummary();
}

function refreshGroupCounts() {
  document.querySelectorAll("#voice-list .group-plugin").forEach(pluginEl => {
    const allInPlugin = pluginEl._items;
    if (!allInPlugin) return;
    const c = _groupCounts(allInPlugin);
    const cs = pluginEl.querySelector(":scope > summary .group-count");
    if (cs) cs.textContent = t("step3.group.plugin_summary", {
      files: allInPlugin.length,
      types: pluginEl._numVTs || 0,
      gen: c.gen,
      userSkip: c.userSkip,
      filterSkip: c.filterSkip,
    });
    pluginEl.querySelectorAll(":scope > .group-voicetype").forEach(vtEl => {
      const vtItems = vtEl._items;
      if (!vtItems) return;
      const vc = _groupCounts(vtItems);
      const cs2 = vtEl.querySelector(":scope > summary .group-count");
      if (cs2) cs2.textContent = t("step3.group.vt_summary", {
        files: vtItems.length,
        gen: vc.gen,
        userSkip: vc.userSkip,
        filterSkip: vc.filterSkip,
      });
    });
  });
}

function buildVoiceRow(item) {
  const k = itemKey(item);
  const row = document.createElement("div");
  row.className = "voice-row review-row";
  row.dataset.key = k;
  const verdict = state.perFileSelections[k];
  if (verdict === "skip") row.classList.add("skipped");
  if (verdict === "force") row.classList.add("forced");
  const effectivelyFilterSkipped =
    item.filter_skipped && verdict !== "force" && !item.whitelisted;
  if (effectivelyFilterSkipped) {
    row.classList.add("filter-skipped");
    row.title = t("step3.filter_skipped_tooltip", {
      reason: item.filter_reason || t("step3.filter_skipped_default_reason"),
    });
  }

  const playBtn = document.createElement("button");
  playBtn.type = "button";
  playBtn.className = "play-btn";
  playBtn.textContent = "▶";
  playBtn.addEventListener("click", () => playAudio(item.source_path, playBtn));

  const stem = document.createElement("span");
  stem.className = "row-stem";
  stem.textContent = item.stem;
  stem.title = `${item.plugin} / ${item.voice_type} / ${item.stem}`;

  const textWrap = document.createElement("span");
  textWrap.className = "row-text";
  if (item.stage_notes && item.stage_notes.length) {
    const badge = document.createElement("span");
    badge.className = "stage-badge";
    badge.textContent = t("step3.badge.stage_stripped", { notes: item.stage_notes.join("/") });
    textWrap.appendChild(badge);
  }
  if (item.script_pitfalls && item.script_pitfalls.length) {
    const pfBadge = document.createElement("span");
    pfBadge.className = "pitfall-badge";
    pfBadge.textContent = `⚠ ${item.script_pitfalls[0].label}`;
    pfBadge.title = item.script_pitfalls.map(p => `${p.label}：${p.advice}`).join("\n");
    textWrap.appendChild(pfBadge);
  }
  const textSpan = document.createElement("span");
  textSpan.className = "row-text-content";
  textSpan.textContent = item.chinese_text || t("step3.no_text");
  textWrap.appendChild(textSpan);

  const inlineEditBtn = document.createElement("button");
  inlineEditBtn.type = "button";
  inlineEditBtn.className = "btn-inline-edit";
  inlineEditBtn.textContent = "✏";
  inlineEditBtn.title = "合成前修改此句中文文本";
  inlineEditBtn.addEventListener("click", async (e) => {
    e.stopPropagation();
    const updated = prompt(`修改待合成台词 (${item.stem})：`, item.chinese_text || "");
    if (updated === null) return;
    const trimmed = updated.trim();
    if (!trimmed || trimmed === item.chinese_text) return;
    try {
      const res = await fetch("/api/text_override", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          mo2_path: state.config.mo2_path,
          plugin: item.plugin,
          voice_type: item.voice_type,
          stem: item.stem,
          text: trimmed,
        }),
      });
      if (res.ok) {
        item.chinese_text = trimmed;
        textSpan.textContent = trimmed;
        textWrap.title = trimmed;
        showToast("✅ 已保存合成前文本微调", 2400);
      }
    } catch (err) {
      showToast(`保存失败: ${err}`);
    }
  });
  textWrap.appendChild(inlineEditBtn);
  textWrap.title = item.raw_chinese_text || item.chinese_text || "";

  const skipCell = document.createElement("span");
  skipCell.className = "row-skip-cell";
  const skipCb = document.createElement("input");
  skipCb.type = "checkbox";
  skipCb.checked = verdict === "skip";
  skipCb.title = t("step3.header_skip_tooltip");
  skipCb.addEventListener("change", () => {
    if (skipCb.checked) state.perFileSelections[k] = "skip";
    else clearVerdict(k);
    row.classList.toggle("skipped", skipCb.checked);
    updateReviewSummary();
    refreshGroupCounts();
  });
  skipCell.appendChild(skipCb);

  row.append(playBtn, stem, textWrap, skipCell);
  return row;
}

// ---------- Audio Playback with Play/Stop Toggle ----------
let currentAudio = null;
let currentPlayBtn = null;

function resetActivePlayButton() {
  if (currentPlayBtn) {
    currentPlayBtn.classList.remove("playing");
    if (currentPlayBtn.dataset.origLabel) {
      currentPlayBtn.textContent = currentPlayBtn.dataset.origLabel;
    }
    currentPlayBtn = null;
  }
}

function playAudio(sourcePath, triggerBtn = null) {
  if (!sourcePath) return;
  if (currentAudio && triggerBtn && triggerBtn === currentPlayBtn) {
    currentAudio.pause();
    currentAudio = null;
    resetActivePlayButton();
    return;
  }
  if (currentAudio) {
    currentAudio.pause();
    currentAudio = null;
    resetActivePlayButton();
  }
  if (triggerBtn && triggerBtn.classList.contains("play-btn")) {
    triggerBtn.dataset.origLabel = triggerBtn.textContent;
    triggerBtn.textContent = "⏹";
    triggerBtn.classList.add("playing");
    currentPlayBtn = triggerBtn;
  }
  const url = `/api/preview?path=${encodeURIComponent(sourcePath)}&_t=${Date.now()}`;
  const audio = new Audio(url);
  currentAudio = audio;
  audio.addEventListener("ended", () => {
    if (currentAudio === audio) {
      currentAudio = null;
      resetActivePlayButton();
    }
  });
  audio.play().catch(err => {
    console.warn("playback failed:", err);
    resetActivePlayButton();
  });
}

let _reviewSearchTimer = null;
document.getElementById("review-search").addEventListener("input", () => {
  clearTimeout(_reviewSearchTimer);
  _reviewSearchTimer = setTimeout(renderVoiceList, 160);
});
document.getElementById("btn-back-to-mods").addEventListener("click", () => showStep("step-mods"));

// ---------- Voice Lab Modal & Audition Comparison History ----------
state.auditionHistory = [];

function resolveCurrentProfile(plugin, voice_type, isDefault) {
  const def = {
    engine: "",
    reference_mode: "voice_bank",
    cloning_mode: "controllable",
    emotion_alpha: 0.75,
    control: "",
    cfg_value: 2.1,
    inference_timesteps: 8,
    denoise: false,
    use_cn_anchor: true,
    speed_mode: "fixed",
    speed: 1.0,
    fx_preset: "none",
    reverb_mix: 1.0,
    spatial_match: true,
    loudness_match: true,
    ...(state.profiles.default || {}),
  };
  if (isDefault) return def;
  const k = `${plugin.toLowerCase()}/${voice_type.toLowerCase()}`;
  return { ...def, ...((state.profiles.profiles && state.profiles.profiles[k]) || {}) };
}

function syncVoiceLabDesignedVisibility() {
  const row = document.getElementById("vl-designed-row");
  const mode = document.getElementById("vl-ref-mode").value;
  if (row) row.classList.toggle("hidden", mode !== "designed");
}

function readVoiceLabForm() {
  const refMode = document.getElementById("vl-ref-mode").value;
  const designedSel = document.getElementById("vl-designed-select");
  return {
    ...(state.voiceLabBase || {}),
    engine: document.getElementById("vl-engine").value,
    reference_mode: refMode,
    designed_voice_id: (refMode === "designed" && designedSel) ? (designedSel.value || "") : "",
    cloning_mode: document.getElementById("vl-cloning-mode").value || "controllable",
    speed_mode: document.getElementById("vl-speed-mode").value,
    speed: parseFloat(document.getElementById("vl-speed").value) || 1.0,
    cfg_value: parseFloat(document.getElementById("vl-cfg").value) || 2.0,
    inference_timesteps: parseInt(document.getElementById("vl-steps").value, 10) || 10,
    emotion_alpha: parseFloat(document.getElementById("vl-emo-alpha").value) ?? 0.75,
    fx_preset: document.getElementById("vl-fx").value,
    reverb_mix: parseFloat((document.getElementById("vl-reverb-mix") || {}).value) ?? 1.0,
    spatial_match: document.getElementById("vl-spatial-match") ? document.getElementById("vl-spatial-match").checked : true,
    denoise: document.getElementById("vl-denoise").checked,
    use_cn_anchor: document.getElementById("vl-cn-anchor").checked,
    loudness_match: document.getElementById("vl-lufs").checked,
    control: document.getElementById("vl-control").value.trim(),
    use_line_emotion: true,
  };
}

function applyProfileToVoiceLabForm(prof) {
  state.voiceLabBase = {...prof};
  document.getElementById("vl-ref-mode").value = prof.reference_mode || "auto";
  const designedSel = document.getElementById("vl-designed-select");
  if (designedSel && prof.designed_voice_id) {
    designedSel.value = prof.designed_voice_id;
  }
  syncVoiceLabDesignedVisibility();
  document.getElementById("vl-cloning-mode").value = prof.cloning_mode || "controllable";
  document.getElementById("vl-engine").value = prof.engine || "";
  document.getElementById("vl-speed-mode").value = prof.speed_mode || "fixed";
  const spd = Number(prof.speed ?? 1.0);
  document.getElementById("vl-speed").value = spd;
  document.getElementById("vl-speed-val").textContent = spd.toFixed(2);
  const cfg = Number(prof.cfg_value ?? 2.0);
  document.getElementById("vl-cfg").value = cfg;
  document.getElementById("vl-cfg-val").textContent = cfg.toFixed(1);
  const steps = parseInt(prof.inference_timesteps ?? 10, 10) || 10;
  document.getElementById("vl-steps").value = steps;
  document.getElementById("vl-steps-val").textContent = String(steps);
  const emo = Number(prof.emotion_alpha ?? 0.75);
  document.getElementById("vl-emo-alpha").value = emo;
  document.getElementById("vl-emo-val").textContent = emo.toFixed(2);
  document.getElementById("vl-fx").value = prof.fx_preset || "none";
  const rmix = Number(prof.reverb_mix ?? 1.0);
  const rmixEl = document.getElementById("vl-reverb-mix");
  if (rmixEl) {
    rmixEl.value = rmix;
    document.getElementById("vl-reverb-mix-val").textContent = rmix.toFixed(2);
  }
  const spMatchEl = document.getElementById("vl-spatial-match");
  if (spMatchEl) spMatchEl.checked = prof.spatial_match !== false;
  document.getElementById("vl-denoise").checked = !!prof.denoise;
  document.getElementById("vl-cn-anchor").checked = !!prof.use_cn_anchor;
  document.getElementById("vl-lufs").checked = prof.loudness_match !== false;
  document.getElementById("vl-control").value = prof.control || "";
  highlightMatchingAuditionTake();
}

function profilesMatch(a, b) {
  if (!a || !b) return false;
  return (
    (a.engine || "") === (b.engine || "") &&
    (a.reference_mode || "auto") === (b.reference_mode || "auto") &&
    (a.designed_voice_id || "") === (b.designed_voice_id || "") &&
    (a.cloning_mode || "controllable") === (b.cloning_mode || "controllable") &&
    (a.speed_mode || "fixed") === (b.speed_mode || "fixed") &&
    Math.abs(Number(a.speed ?? 1.0) - Number(b.speed ?? 1.0)) < 0.01 &&
    Math.abs(Number(a.cfg_value ?? 2.0) - Number(b.cfg_value ?? 2.0)) < 0.05 &&
    parseInt(a.inference_timesteps ?? 10, 10) === parseInt(b.inference_timesteps ?? 10, 10) &&
    Math.abs(Number(a.emotion_alpha ?? 0.75) - Number(b.emotion_alpha ?? 0.75)) < 0.02 &&
    (a.fx_preset || "none") === (b.fx_preset || "none") &&
    Math.abs(Number(a.reverb_mix ?? 1.0) - Number(b.reverb_mix ?? 1.0)) < 0.03 &&
    Boolean(a.spatial_match !== false) === Boolean(b.spatial_match !== false) &&
    Boolean(a.denoise) === Boolean(b.denoise) &&
    Boolean(a.use_cn_anchor) === Boolean(b.use_cn_anchor) &&
    Boolean(a.loudness_match !== false) === Boolean(b.loudness_match !== false) &&
    (a.control || "").trim() === (b.control || "").trim()
  );
}

function highlightMatchingAuditionTake() {
  const cur = readVoiceLabForm();
  document.querySelectorAll("#vl-history-list .audition-take-card").forEach(card => {
    const idx = parseInt(card.dataset.idx, 10);
    const take = state.auditionHistory[idx];
    const matched = take && profilesMatch(cur, take.profile);
    card.classList.toggle("active-params", !!matched);
    const badge = card.querySelector(".take-active-pill");
    if (badge) badge.classList.toggle("hidden", !matched);
  });
}

function buildTakeChips(take) {
  const p = take.profile || {};
  const chips = [];
  const engMap = { voxcpm: "VoxCPM2", indextts2: "IndexTTS2", cosyvoice3: "CosyVoice3", qwen: "Qwen3-TTS" };
  const engCode = take.engine || p.engine || state.config.tts_engine || "voxcpm";
  chips.push({ text: engMap[engCode] || engCode, accent: true });

  const refLabels = { auto: "智能参考", voice_bank: "强制音色池", per_line: "逐句克隆", designed: "原创声线" };
  chips.push({ text: refLabels[p.reference_mode || "auto"] || p.reference_mode, accent: p.reference_mode === "designed" });
  if (p.cloning_mode === "ultimate") {
    chips.push({ text: "原声韵律直刻", accent: true });
  }

  if (p.speed_mode === "dynamic") {
    chips.push({ text: "动态口型语速" });
  } else if (Math.abs(Number(p.speed ?? 1.0) - 1.0) >= 0.01) {
    chips.push({ text: `语速 ${Number(p.speed).toFixed(2)}x` });
  }

  if (engCode === "voxcpm") {
    chips.push({ text: `CFG ${Number(p.cfg_value ?? 2.0).toFixed(1)}` });
  } else if (engCode === "indextts2") {
    chips.push({ text: `情绪 ${Number(p.emotion_alpha ?? 0.75).toFixed(2)}` });
  }

  const fxMap = {
    auto: take.fx_applied && take.fx_applied !== "none" ? `滤镜:自动(${take.fx_applied})` : "滤镜:自动",
    helmet_muffled: "滤镜:铁盔闷音",
    ghost_ethereal: "滤镜:幽灵空灵",
    daedric_overlord: "滤镜:魔神低频",
    cave_reverb: "滤镜:洞穴混响",
  };
  if (p.fx_preset && p.fx_preset !== "none") {
    chips.push({ text: fxMap[p.fx_preset] || p.fx_preset, accent: true });
  }
  if (p.loudness_match !== false) chips.push({ text: "LUFS响度" });
  if (p.denoise) chips.push({ text: "降噪" });
  if (p.use_cn_anchor) chips.push({ text: "中文锚点", accent: true });
  if (p.control) {
    const shortCtrl = p.control.length > 14 ? p.control.slice(0, 14) + "…" : p.control;
    chips.push({ text: `指令: ${shortCtrl}`, accent: true });
  }
  return chips;
}

function renderAuditionHistory() {
  const wrap = document.getElementById("vl-history-wrap");
  const listEl = document.getElementById("vl-history-list");
  if (!wrap || !listEl) return;
  listEl.innerHTML = "";

  const takes = state.auditionHistory || [];
  if (!takes.length) {
    wrap.classList.add("hidden");
    return;
  }
  wrap.classList.remove("hidden");
  const curForm = readVoiceLabForm();

  takes.forEach((take, idx) => {
    const seqNum = take.seq || (takes.length - idx);
    const matched = profilesMatch(curForm, take.profile);

    const card = document.createElement("div");
    card.className = "audition-take-card" + (matched ? " active-params" : "");
    card.dataset.idx = String(idx);

    // Left: Play generated + Play original
    const playCol = document.createElement("div");
    playCol.className = "take-play-col";

    const playGenBtn = document.createElement("button");
    playGenBtn.type = "button";
    playGenBtn.className = "play-btn";
    playGenBtn.textContent = "▶";
    playGenBtn.title = "播放此方案合成音频（再次点击停止）";
    playGenBtn.addEventListener("click", () => playAudio(take.generated_wav, playGenBtn));

    const playOrigBtn = document.createElement("button");
    playOrigBtn.type = "button";
    playOrigBtn.className = "take-orig-btn";
    playOrigBtn.textContent = t("preview.btn_play_original");
    playOrigBtn.title = t("preview.btn_play_original_tooltip");
    playOrigBtn.disabled = !take.original_wav;
    playOrigBtn.addEventListener("click", () => {
      if (take.original_wav) playAudio(take.original_wav);
    });
    playCol.append(playGenBtn, playOrigBtn);

    // Middle: Title + Metrics + Parameter Chips
    const body = document.createElement("div");
    body.className = "take-body";

    const titleRow = document.createElement("div");
    titleRow.className = "take-title-row";

    const seqSpan = document.createElement("span");
    seqSpan.className = "take-seq";
    seqSpan.textContent = `#${seqNum}`;

    const activePill = document.createElement("span");
    activePill.className = "pill pill-emerald take-active-pill" + (matched ? "" : " hidden");
    activePill.textContent = t("voicelab.badge_active_params");

    const sampleSpan = document.createElement("span");
    sampleSpan.className = "take-sample";
    const snippet = (take.text || "").slice(0, 22);
    sampleSpan.textContent = snippet ? `${snippet}` : (take.stem || "");
    sampleSpan.title = `${take.stem || ""} — ${take.text || ""}`;

    const metricsSpan = document.createElement("span");
    metricsSpan.className = "take-metrics";
    const oDur = take.original_stats ? `${take.original_stats.duration}s` : "?";
    const gDur = take.generated_stats ? `${take.generated_stats.duration}s` : "?";
    const dbfs = take.generated_stats && take.generated_stats.dbfs !== undefined
      ? ` · ${take.generated_stats.dbfs} dBFS`
      : "";
    const timeStr = take.created_at ? ` · ${take.created_at}` : "";
    metricsSpan.textContent = `${oDur} → ${gDur}${dbfs}${timeStr}`;

    titleRow.append(seqSpan, activePill, sampleSpan, metricsSpan);

    const chipsRow = document.createElement("div");
    chipsRow.className = "take-chips";
    for (const c of buildTakeChips(take)) {
      const ch = document.createElement("span");
      ch.className = "take-chip" + (c.accent ? " take-chip-accent" : "");
      ch.textContent = c.text;
      chipsRow.appendChild(ch);
    }

    body.append(titleRow, chipsRow);

    // Right: Restore params | Use & Save | Delete
    const actions = document.createElement("div");
    actions.className = "take-actions";

    const applyBtn = document.createElement("button");
    applyBtn.type = "button";
    applyBtn.className = "btn-secondary btn-sm";
    applyBtn.textContent = t("voicelab.btn_apply_take");
    applyBtn.addEventListener("click", () => {
      if (take.profile) {
        applyProfileToVoiceLabForm(take.profile);
        showToast(t("voicelab.toast_restored", { seq: seqNum }), 2800);
      }
    });

    const useSaveBtn = document.createElement("button");
    useSaveBtn.type = "button";
    useSaveBtn.className = "btn-primary btn-sm";
    useSaveBtn.textContent = t("voicelab.btn_use_save_take");
    useSaveBtn.addEventListener("click", async () => {
      if (take.profile) applyProfileToVoiceLabForm(take.profile);
      await saveVoiceLabProfile();
    });

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "take-del-btn";
    delBtn.textContent = "×";
    delBtn.title = t("voicelab.btn_del_take");
    delBtn.addEventListener("click", async () => {
      await fetch("/api/audition_history", {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ take_id: take.take_id || "" }),
      }).catch(() => {});
      state.auditionHistory.splice(idx, 1);
      renderAuditionHistory();
    });

    actions.append(applyBtn, useSaveBtn, delBtn);
    card.append(playCol, body, actions);
    listEl.appendChild(card);
  });
}

async function loadAuditionHistoryForSpeaker(plugin, voice_type) {
  try {
    const qs = `plugin=${encodeURIComponent(plugin || "")}&voice_type=${encodeURIComponent(voice_type || "")}`;
    const res = await fetch(`/api/audition_history?${qs}`);
    const data = await res.json();
    state.auditionHistory = (res.ok && data.ok && Array.isArray(data.takes)) ? data.takes : [];
  } catch {
    state.auditionHistory = [];
  }
  if (state.auditionHistory.length > 0) {
    state.lastAuditionGen = state.auditionHistory[0].generated_wav || "";
    state.lastAuditionOrig = state.auditionHistory[0].original_wav || "";
    document.getElementById("btn-vl-play-gen").disabled = !state.lastAuditionGen;
  }
  renderAuditionHistory();
}

function currentSelectedSampleSourcePath() {
  const ctx = state.voiceLabContext;
  if (!ctx || !ctx.items || !ctx.items.length) return state.lastAuditionOrig || "";
  const idx = parseInt(document.getElementById("vl-sample-select").value, 10) || 0;
  const sample = ctx.items[idx] || ctx.items[0];
  return (sample && sample.source_path) || state.lastAuditionOrig || "";
}

async function openVoiceLab(ctx) {
  await saveConfig();
  await Promise.all([loadVoiceProfiles(), refreshVoiceDesignLibrary()]);
  state.voiceLabContext = ctx;
  const prof = resolveCurrentProfile(ctx.plugin || "", ctx.voice_type || "", !!ctx.isDefault);

  document.getElementById("voicelab-title").textContent = ctx.isDefault
    ? `🎛️ ${t("step1.btn_global_profile")}`
    : `🎛️ ${ctx.plugin} / ${ctx.voice_type}`;
  document.getElementById("voicelab-subtitle").textContent = ctx.isDefault
    ? "应用于所有未单独微调的角色。建议保持「黄金音色池优先」与「LUFS 响度对齐」开启。"
    : `当前角色共 ${ctx.items ? ctx.items.length : 0} 条语音 — 每次点击「试合成」都会自动保留参数与试听记录供横向对比。`;

  applyProfileToVoiceLabForm(prof);

  const audBox = document.getElementById("vl-audition-box");
  const sampleSel = document.getElementById("vl-sample-select");
  sampleSel.innerHTML = "";
  document.getElementById("vl-audition-status").textContent = "";
  state.lastAuditionGen = "";
  state.lastAuditionOrig = "";
  document.getElementById("btn-vl-play-gen").disabled = true;

  if (!ctx.isDefault && ctx.items && ctx.items.length > 0) {
    audBox.classList.remove("hidden");
    ctx.items.slice(0, 30).forEach((it, idx) => {
      const opt = document.createElement("option");
      opt.value = String(idx);
      opt.textContent = `${it.stem} — ${(it.chinese_text || "").slice(0, 42)}`;
      sampleSel.appendChild(opt);
    });
    document.getElementById("btn-vl-play-orig").disabled = false;
    await loadAuditionHistoryForSpeaker(ctx.plugin, ctx.voice_type);
  } else {
    state.auditionHistory = [];
    renderAuditionHistory();
    audBox.classList.add("hidden");
  }

  document.getElementById("voicelab-modal").classList.remove("hidden");
}

["vl-speed", "vl-cfg", "vl-emo-alpha", "vl-steps", "vl-reverb-mix"].forEach(id => {
  const sliderEl = document.getElementById(id);
  if (!sliderEl) return;
  sliderEl.addEventListener("input", (e) => {
    const map = {
      "vl-speed": ["vl-speed-val", 2],
      "vl-cfg": ["vl-cfg-val", 1],
      "vl-emo-alpha": ["vl-emo-val", 2],
      "vl-steps": ["vl-steps-val", 0],
      "vl-reverb-mix": ["vl-reverb-mix-val", 2],
    };
    const [labelId, digits] = map[id];
    document.getElementById(labelId).textContent = Number(e.target.value).toFixed(digits);
    highlightMatchingAuditionTake();
  });
});

["vl-ref-mode", "vl-designed-select", "vl-cloning-mode", "vl-engine", "vl-speed-mode", "vl-fx", "vl-spatial-match", "vl-denoise", "vl-cn-anchor", "vl-lufs", "vl-control"].forEach(id => {
  const el = document.getElementById(id);
  if (el) el.addEventListener("input", highlightMatchingAuditionTake);
  if (el) el.addEventListener("change", () => {
    if (id === "vl-ref-mode") syncVoiceLabDesignedVisibility();
    if (id === "vl-designed-select") {
      const picked = state.vdLibrary.find(v => v.voice_id === el.value);
      const ctrlEl = document.getElementById("vl-control");
      if (picked && picked.recommended_control && ctrlEl && !ctrlEl.value.trim()) {
        ctrlEl.value = picked.recommended_control;
      }
    }
    highlightMatchingAuditionTake();
  });
});

const vlOpenDesignerBtn = document.getElementById("btn-vl-open-designer");
if (vlOpenDesignerBtn) {
  vlOpenDesignerBtn.addEventListener("click", async () => {
    document.getElementById("voicelab-modal").classList.add("hidden");
    await initVoiceDesigner();
    showStep("step-designer");
  });
}

document.querySelectorAll(".vl-preset-btn").forEach(btn => {
  btn.addEventListener("click", () => {
    const styleStr = btn.dataset.style || "";
    document.getElementById("vl-control").value = styleStr;
    if (styleStr) {
      document.getElementById("vl-cloning-mode").value = "controllable";
      if (parseInt(document.getElementById("vl-steps").value, 10) < 14) {
        document.getElementById("vl-steps").value = 16;
        document.getElementById("vl-steps-val").textContent = "16";
      }
    }
    highlightMatchingAuditionTake();
  });
});

document.getElementById("btn-global-profile").addEventListener("click", () => openVoiceLab({ isDefault: true }));
document.getElementById("btn-rail-global-profile").addEventListener("click", () => openVoiceLab({ isDefault: true }));
document.getElementById("btn-review-global-lab").addEventListener("click", () => openVoiceLab({ isDefault: true }));
document.getElementById("btn-vl-cancel").addEventListener("click", () => {
  document.getElementById("voicelab-modal").classList.add("hidden");
});

document.getElementById("btn-vl-audition").addEventListener("click", async () => {
  const ctx = state.voiceLabContext;
  if (!ctx || !ctx.items || !ctx.items.length) return;
  const idx = parseInt(document.getElementById("vl-sample-select").value, 10) || 0;
  const sample = ctx.items[idx] || ctx.items[0];
  const statusEl = document.getElementById("vl-audition-status");
  const btn = document.getElementById("btn-vl-audition");
  const snapshotProfile = readVoiceLabForm();
  btn.disabled = true;
  statusEl.textContent = "⏳ 正在调用本地 TTS 引擎试合成（首次唤醒模型约需 15–25 秒）…";

  try {
    const res = await fetch("/api/audition", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        mo2_path: state.config.mo2_path,
        source_path: sample.source_path,
        text: sample.chinese_text,
        plugin: ctx.plugin,
        voice_type: ctx.voice_type,
        profile: snapshotProfile,
        candidate_sources: ctx.items.slice(0, 48).map(i => i.source_path),
      }),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      statusEl.textContent = `❌ 试听失败: ${data.message || res.statusText}`;
      return;
    }
    state.lastAuditionOrig = data.original_wav;
    state.lastAuditionGen = data.generated_wav;
    document.getElementById("btn-vl-play-orig").disabled = false;
    document.getElementById("btn-vl-play-gen").disabled = false;

    const takeRec = data.take || {
      take_id: `local_${Date.now()}`,
      seq: (state.auditionHistory.length ? (state.auditionHistory[0].seq || state.auditionHistory.length) : 0) + 1,
      created_at: new Date().toTimeString().slice(0, 8),
      plugin: ctx.plugin,
      voice_type: ctx.voice_type,
      stem: sample.stem,
      text: sample.chinese_text,
      engine: data.engine,
      profile: snapshotProfile,
      original_wav: data.original_wav,
      generated_wav: data.generated_wav,
      original_stats: data.original_stats,
      generated_stats: data.generated_stats,
    };
    state.auditionHistory.unshift(takeRec);
    renderAuditionHistory();

    const origDur = data.original_stats ? `${data.original_stats.duration}s` : "?";
    const genDur = data.generated_stats ? `${data.generated_stats.duration}s` : "?";
    statusEl.textContent = `✅ 方案 #${takeRec.seq || 1} 已加入下方对比列表（引擎: ${data.engine} ｜ 英文原声 ${origDur} → 中文合成 ${genDur}）`;
    playAudio(state.lastAuditionGen);
  } catch (err) {
    statusEl.textContent = `❌ 请求错误: ${err}`;
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("btn-vl-play-orig").addEventListener("click", () => {
  const src = currentSelectedSampleSourcePath();
  if (src) playAudio(src);
});
document.getElementById("btn-vl-play-gen").addEventListener("click", () => {
  if (state.lastAuditionGen) playAudio(state.lastAuditionGen);
});

document.getElementById("btn-vl-clear-history").addEventListener("click", async () => {
  const ctx = state.voiceLabContext;
  if (!ctx || !state.auditionHistory.length) return;
  if (!confirm(t("voicelab.confirm_clear_history"))) return;
  await fetch("/api/audition_history", {
    method: "DELETE",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ plugin: ctx.plugin || "", voice_type: ctx.voice_type || "" }),
  }).catch(() => {});
  state.auditionHistory = [];
  renderAuditionHistory();
});

async function saveVoiceLabProfile() {
  const ctx = state.voiceLabContext;
  if (!ctx) return;
  const mo2 = document.getElementById("mo2-path").value.trim() || state.config.mo2_path;
  if (!mo2) {
    showToast("⚠ " + t("preview.alert_mo2_first"));
    return;
  }
  const res = await fetch("/api/profiles", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      mo2_path: mo2,
      is_default: !!ctx.isDefault,
      plugin: ctx.plugin || "",
      voice_type: ctx.voice_type || "",
      profile: readVoiceLabForm(),
    }),
  });
  if (res.ok) {
    await loadVoiceProfiles();
    document.getElementById("voicelab-modal").classList.add("hidden");
    showToast("✅ " + t("voicelab.saved_toast"));
    if (state.voiceItems.length) renderVoiceList();
  }
}

document.getElementById("btn-vl-save").addEventListener("click", saveVoiceLabProfile);

// ---------- Preview & QA Inspector ----------
function openPreviewWorkspace(mo2Path, csvPath) {
  showStep("step-preview");
  const summary = document.getElementById("preview-summary");
  const container = document.getElementById("preview-list");
  if (summary) {
    summary.textContent = "⏳ 正在读取已生成语音与汉化台词信息，请稍候…";
  }
  if (container && state.previewItems.length === 0) {
    container.innerHTML = `<div class="empty-hint">⏳ 正在扫描输出目录并匹配台词与真实音频时长…</div>`;
  }
  socket.emit("load_output_voices", {
    mo2_path: mo2Path,
    csv_path: csvPath || "",
  });
}

document.getElementById("btn-preview-output").addEventListener("click", async () => {
  await saveConfig();
  if (!state.config.mo2_path) {
    showToast("⚠ " + t("preview.alert_mo2_first"));
    showStep("step-config");
    document.getElementById("mo2-path").focus();
    return;
  }
  openPreviewWorkspace(state.config.mo2_path, state.config.csv_path || "");
});

document.getElementById("btn-complete-preview").addEventListener("click", () => {
  openPreviewWorkspace(state.config.mo2_path, state.config.csv_path || "");
});

document.getElementById("btn-preview-back").addEventListener("click", () => showStep("step-config"));
document.getElementById("preview-search").addEventListener("input", renderPreviewList);
document.getElementById("preview-only-suspect").addEventListener("change", renderPreviewList);

document.getElementById("btn-preview-expand").addEventListener("click", () => {
  document.querySelectorAll("#preview-list details").forEach(d => { d.open = true; });
});
document.getElementById("btn-preview-collapse").addEventListener("click", () => {
  state.openGroups.clear();
  document.querySelectorAll("#preview-list details").forEach(d => { d.open = false; });
});

socket.on("output_voices", ({ items, output_dir, message }) => {
  state.previewItems = items || [];
  state.lastPreviewSummary = {
    count: state.previewItems.length,
    output_dir,
    message,
  };
  if (state.openGroups.size === 0 && state.previewItems.length > 0 && state.previewItems.length <= 250) {
    state.openGroups.add(state.previewItems[0].plugin);
  }
  renderPreviewSummary();
  showStep("step-preview");
  Director.load(state.previewItems);
  if (!document.getElementById("dr-tree").hidden) renderPreviewList();
});

function renderPreviewSummary() {
  const s = state.lastPreviewSummary;
  if (!s) return;
  const summary = document.getElementById("preview-summary");
  const suspects = state.previewItems.filter(i => (i.suspicion_score || 0) > 0).length;
  const edited = state.previewItems.filter(i => i.has_override).length;

  document.getElementById("kpi-prev-total").textContent = String(s.count);
  document.getElementById("kpi-prev-suspect").textContent = String(suspects);
  document.getElementById("kpi-prev-edited").textContent = String(edited);

  if (s.count === 0) {
    summary.textContent = s.message || t("preview.summary_empty", { dir: s.output_dir || "" });
  } else {
    summary.textContent = t("preview.summary", { n: s.count, dir: s.output_dir || "" });
  }
}

function filteredPreviewItems() {
  const q = (document.getElementById("preview-search").value || "").toLowerCase().trim();
  const onlySuspect = document.getElementById("preview-only-suspect").checked;
  return state.previewItems.filter(it => {
    if (onlySuspect && !(it.suspicion_score > 0)) return false;
    if (!q) return true;
    return (
      it.stem.toLowerCase().includes(q) ||
      it.voice_type.toLowerCase().includes(q) ||
      it.plugin.toLowerCase().includes(q) ||
      (it.chinese_text || "").toLowerCase().includes(q)
    );
  });
}

function findPreviewRow(keyOrStem) {
  return (
    document.querySelector(`#preview-list .voice-row[data-key="${CSS.escape(keyOrStem)}"]`) ||
    document.querySelector(`#preview-list .voice-row[data-stem="${CSS.escape(keyOrStem)}"]`)
  );
}

function renderPreviewList() {
  const container = document.getElementById("preview-list");
  container.innerHTML = "";

  const items = filteredPreviewItems();
  const onlySuspect = document.getElementById("preview-only-suspect").checked;
  const isFiltering = onlySuspect || !!document.getElementById("preview-search").value.trim();
  const grouped = groupItemsByPluginVT(items);

  if (grouped.size === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-hint";
    empty.textContent = t("step3.no_match");
    container.appendChild(empty);
    return;
  }

  const sortedPlugins = [...grouped.keys()].sort((a, b) => a.localeCompare(b));
  for (const plugin of sortedPlugins) {
    const byVT = grouped.get(plugin);
    const pluginCount = [...byVT.values()].reduce((n, arr) => n + arr.length, 0);

    const pluginEl = document.createElement("details");
    pluginEl.className = "group-plugin";
    pluginEl.open = isFiltering || state.openGroups.has(plugin);
    pluginEl.addEventListener("toggle", () => {
      if (pluginEl.open) state.openGroups.add(plugin);
      else state.openGroups.delete(plugin);
    });

    const pluginSummary = document.createElement("summary");
    pluginSummary.innerHTML =
      `<span class="group-name">📁 ${escapeHtml(plugin)}</span>` +
      `<span class="group-count">${escapeHtml(t("preview.group_summary", {
        files: pluginCount, types: byVT.size,
      }))}</span>`;
    pluginEl.appendChild(pluginSummary);

    const sortedVTs = [...byVT.keys()].sort((a, b) => a.localeCompare(b));
    for (const vt of sortedVTs) {
      const vtItems = byVT.get(vt);
      const vtKey = `${plugin}//${vt}`;

      const vtEl = document.createElement("details");
      vtEl.className = "group-voicetype";
      vtEl.open = isFiltering || state.openGroups.has(vtKey);
      vtEl.addEventListener("toggle", () => {
        if (vtEl.open) state.openGroups.add(vtKey);
        else state.openGroups.delete(vtKey);
      });

      const vtSummary = document.createElement("summary");
      const overrideCount = vtItems.filter(i => i.has_override).length;
      const vtSummaryText = overrideCount
        ? t("preview.vt_summary_edited", { files: vtItems.length, edited: overrideCount })
        : t("preview.vt_summary", { files: vtItems.length });
      vtSummary.innerHTML =
        `<span class="group-name">${escapeHtml(vt)}</span>` +
        `<span class="group-count">${escapeHtml(vtSummaryText)}</span>`;
      vtEl.appendChild(vtSummary);

      const list = document.createElement("div");
      list.className = "group-rows";
      vtItems.sort((a, b) => (b.suspicion_score || 0) - (a.suspicion_score || 0) || a.stem.localeCompare(b.stem));
      for (const it of vtItems) list.appendChild(buildPreviewRow(it));
      vtEl.appendChild(list);
      pluginEl.appendChild(vtEl);
    }
    container.appendChild(pluginEl);
  }
  attachDampedWheel(container);
}

function buildPreviewRow(item) {
  const k = itemKey(item);
  const row = document.createElement("div");
  row.className = "voice-row preview-row";
  if (item.has_override) row.classList.add("has-override");
  row.dataset.key = k;
  row.dataset.stem = item.stem;

  const playBtn = document.createElement("button");
  playBtn.type = "button";
  playBtn.className = "play-btn";
  playBtn.textContent = "▶";
  playBtn.title = t("preview.btn_play_cn_tooltip");
  playBtn.addEventListener("click", () => playAudio(item.source_path, playBtn));

  const stem = document.createElement("span");
  stem.className = "row-stem";
  stem.textContent = item.stem;
  stem.title = k;

  const text = document.createElement("span");
  text.className = "row-text";
  if (item.qa_flags && item.qa_flags.length) {
    const b = document.createElement("span");
    b.className = "suspect-badge";
    b.textContent = item.qa_flags.join(" · ");
    text.appendChild(b);
  }
  if (item.gen_duration != null) {
    const d = document.createElement("span");
    d.className = "dur-badge";
    if (item.orig_duration != null) {
      d.textContent = `${Number(item.orig_duration).toFixed(1)}s → ${Number(item.gen_duration).toFixed(1)}s`;
      d.title = `英文原声 ${Number(item.orig_duration).toFixed(2)}s / 中文配音 ${Number(item.gen_duration).toFixed(2)}s`;
    } else {
      d.textContent = `${Number(item.gen_duration).toFixed(1)}s`;
      d.title = `中文配音时长 ${Number(item.gen_duration).toFixed(2)}s`;
    }
    text.appendChild(d);
  }
  text.appendChild(document.createTextNode(item.chinese_text || t("step3.no_text")));
  text.title = item.chinese_text || "";

  const actions = document.createElement("div");
  actions.className = "row-actions";

  const origBtn = document.createElement("button");
  origBtn.type = "button";
  origBtn.textContent = "▶ " + t("preview.btn_play_original");
  origBtn.disabled = !item.original_path;
  origBtn.title = item.original_path
    ? t("preview.btn_play_original_tooltip")
    : t("preview.btn_play_original_disabled_tooltip");
  origBtn.addEventListener("click", () => {
    if (item.original_path) playAudio(item.original_path);
  });

  const editBtn = document.createElement("button");
  editBtn.type = "button";
  editBtn.textContent = "✏ " + t("preview.btn_edit");
  editBtn.title = t("preview.btn_edit_tooltip");
  editBtn.disabled = !item.original_path;
  editBtn.addEventListener("click", () => openEditModal(item));

  const delBtn = document.createElement("button");
  delBtn.type = "button";
  delBtn.className = "btn-delete";
  delBtn.textContent = t("preview.btn_delete");
  delBtn.title = t("preview.btn_delete_tooltip");
  delBtn.addEventListener("click", () => confirmDelete(item));

  actions.append(origBtn, editBtn, delBtn);
  row.append(playBtn, stem, text, actions);
  return row;
}

// ---------- Edit / Regenerate Modal ----------
function openEditModal(item) {
  state.editingItem = item;
  document.getElementById("edit-modal-meta").textContent =
    `${item.plugin} / ${item.voice_type} / ${item.stem}`;
  document.getElementById("edit-text").value = item.chinese_text || "";
  document.getElementById("edit-style").value = item.style_override || "";
  const mode = document.getElementById("edit-mode");
  mode.value = item.style_override == null ? "inherit" : item.style_override === "" ? "neutral" : "custom";
  document.getElementById("edit-style").oninput = e => mode.value = e.target.value.trim() ? "custom" : "inherit";
  document.getElementById("edit-tail").value = item.splice_tail_from_sec || 0;
  const spliceEl = document.getElementById("edit-splice");
  if (spliceEl) spliceEl.value = item.splice_prefix_sec ? Number(item.splice_prefix_sec).toFixed(3) : "";
  document.getElementById("edit-modal-status").textContent = "";
  setEditModalBusy(false);
  document.getElementById("edit-modal").classList.remove("hidden");
  document.getElementById("edit-text").focus();
}

function closeEditModal() {
  state.editingItem = null;
  document.getElementById("edit-modal").classList.add("hidden");
}

function setEditModalBusy(busy) {
  document.getElementById("btn-regen-confirm").disabled = busy;
  document.getElementById("btn-regen-cancel").disabled = busy;
  document.getElementById("edit-text").disabled = busy;
  document.getElementById("edit-style").disabled = busy;
  const spliceEl = document.getElementById("edit-splice");
  if (spliceEl) spliceEl.disabled = busy;
  for (const id of ["edit-mode","edit-tail"]) document.getElementById(id).disabled = busy;
}

const detectSpliceBtn = document.getElementById("btn-detect-splice");
if (detectSpliceBtn) {
  detectSpliceBtn.addEventListener("click", async () => {
    const item = state.editingItem;
    if (!item || !item.original_path) return;
    detectSpliceBtn.disabled = true;
    try {
      const res = await fetch("/api/detect_splice", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source_path: item.original_path }),
      });
      const data = await res.json();
      if (res.ok && data.ok && data.suggested_splice_sec != null) {
        document.getElementById("edit-splice").value = Number(data.suggested_splice_sec).toFixed(2);
        document.getElementById("edit-modal-status").textContent =
          `✅ 检测到前导气口/笑声静音谷切点：${Number(data.suggested_splice_sec).toFixed(2)} 秒`;
      } else {
        document.getElementById("edit-modal-status").textContent = "ℹ 未检测到明显的前导独立气口停顿谷。";
      }
    } catch (err) {
      document.getElementById("edit-modal-status").textContent = `检测失败: ${err}`;
    } finally {
      detectSpliceBtn.disabled = false;
    }
  });
}

document.getElementById("btn-regen-cancel").addEventListener("click", closeEditModal);

document.getElementById("btn-regen-confirm").addEventListener("click", () => {
  const item = state.editingItem;
  if (!item) return;
  const newText = document.getElementById("edit-text").value.trim();
  if (!newText) {
    document.getElementById("edit-modal-status").textContent = t("modal.edit.empty_text");
    return;
  }
  const styleVal = document.getElementById("edit-style").value.trim();
  const spliceEl = document.getElementById("edit-splice");
  const spliceRaw = spliceEl ? spliceEl.value.trim() : "";
  const spliceVal = Number(spliceRaw);
  const mode = document.getElementById("edit-mode").value;
  const tail = Number(document.getElementById("edit-tail").value);
  if (mode === "custom" && !styleVal || spliceVal < 0 || tail < 0 || tail > 0 && tail <= spliceVal) {
    document.getElementById("edit-modal-status").textContent = "请检查语气与前后切点 / Check style and cuts";
    return;
  }
  setEditModalBusy(true);
  document.getElementById("edit-modal-status").textContent = "⏳ " + t("modal.edit.regenerating");
  socket.emit("regenerate_voice", {
    mo2_path: state.config.mo2_path,
    stem: item.stem,
    voice_type: item.voice_type,
    plugin: item.plugin,
    new_text: newText,
    style_override: mode === "inherit" ? null : mode === "neutral" ? "" : styleVal,
    splice_tail_from_sec: tail,
    splice_prefix_sec: (spliceVal !== null && !Number.isNaN(spliceVal)) ? spliceVal : null,
  });
});

socket.on("regen_complete", ({ key, stem, new_text, splice_prefix_sec, splice_tail_from_sec, style_override, has_override, gen_duration, orig_duration }) => {
  const lookupKey = key || stem;
  const it = state.previewItems.find(p => itemKey(p) === lookupKey || (!key && p.stem === stem));
  if (it) {
    it.chinese_text = new_text;
    if (style_override !== undefined) it.style_override = style_override;
    it.splice_prefix_sec = splice_prefix_sec ?? it.splice_prefix_sec;
    it.splice_tail_from_sec = splice_tail_from_sec ?? it.splice_tail_from_sec;
    if (gen_duration !== undefined) it.gen_duration = gen_duration;
    if (orig_duration !== undefined) it.orig_duration = orig_duration;
    it.has_override = !!has_override;
    it.suspicion_score = 0;
    it.qa_flags = [];
  }
  const row = findPreviewRow(lookupKey);
  if (row) {
    row.classList.toggle("has-override", !!has_override);
    const textEl = row.querySelector(".row-text");
    if (textEl) {
      textEl.innerHTML = "";
      const gDur = it ? it.gen_duration : gen_duration;
      const oDur = it ? it.orig_duration : orig_duration;
      if (gDur != null) {
        const d = document.createElement("span");
        d.className = "dur-badge";
        d.textContent = oDur != null
          ? `${Number(oDur).toFixed(1)}s → ${Number(gDur).toFixed(1)}s`
          : `${Number(gDur).toFixed(1)}s`;
        textEl.appendChild(d);
      }
      textEl.appendChild(document.createTextNode(new_text || t("step3.no_text")));
      textEl.title = new_text || "";
    }
  }
  renderPreviewSummary();
  if (state.editingItem && (itemKey(state.editingItem) === lookupKey || state.editingItem.stem === stem)) {
    setEditModalBusy(false);
    document.getElementById("edit-modal-status").textContent = t("modal.edit.done");
    setTimeout(closeEditModal, 450);
  }
});

socket.on("regen_failed", ({ key, stem, message }) => {
  const lookupKey = key || stem;
  if (state.editingItem && (itemKey(state.editingItem) === lookupKey || state.editingItem.stem === stem)) {
    setEditModalBusy(false);
    document.getElementById("edit-modal-status").textContent = t("modal.edit.failed", { message });
  } else {
    showToast(t("error.regen_failed", { message }));
  }
});

function confirmDelete(item) {
  const ok = confirm(t("modal.delete.confirm", { stem: `${item.plugin}/${item.voice_type}/${item.stem}` }));
  if (!ok) return;
  socket.emit("delete_voice", {
    mo2_path: state.config.mo2_path,
    stem: item.stem,
    voice_type: item.voice_type,
    plugin: item.plugin,
  });
}

socket.on("delete_complete", ({ key, stem }) => {
  const lookupKey = key || stem;
  state.previewItems = state.previewItems.filter(p => itemKey(p) !== lookupKey);
  const row = findPreviewRow(lookupKey);
  if (row) {
    const vtGroup = row.closest(".group-voicetype");
    const pluginGroup = row.closest(".group-plugin");
    row.remove();
    if (vtGroup && !vtGroup.querySelector(".voice-row")) vtGroup.remove();
    if (pluginGroup && !pluginGroup.querySelector(".voice-row")) pluginGroup.remove();
  }
  renderPreviewSummary();
});

socket.on("delete_failed", ({ stem, message }) => {
  showToast(t("error.delete_failed", { stem, message }));
});

// ---------- Export Standalone .7z Archive Modal ----------
async function openExportModal() {
  const mo2 = state.config.mo2_path || document.getElementById("mo2-path").value.trim();
  if (!mo2) {
    showToast("⚠ " + t("preview.alert_mo2_first"));
    return;
  }
  document.getElementById("export-modal-status").textContent = "";
  document.getElementById("btn-export-confirm").disabled = false;
  document.getElementById("export-modal").classList.remove("hidden");

  const box = document.getElementById("export-plugins-box");
  if (box) {
    box.innerHTML = "<span class='field-hint'>正在读取已生成插件列表…</span>";
    try {
      const res = await fetch(`/api/output_plugins?mo2_path=${encodeURIComponent(mo2)}`);
      const data = await res.json();
      const plugins = (res.ok && data.ok && Array.isArray(data.plugins)) ? data.plugins : [];
      box.innerHTML = "";
      if (!plugins.length) {
        box.innerHTML = "<span class='field-hint'>未检测到已生成的语音插件目录。</span>";
      } else {
        plugins.forEach(p => {
          const lbl = document.createElement("label");
          lbl.className = "export-plugin-row";
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.value = p.name;
          cb.checked = true;
          cb.addEventListener("change", () => {
            const checked = [...box.querySelectorAll("input[type=checkbox]:checked")].map(i => i.value);
            const nameInput = document.getElementById("export-archive-name");
            if (checked.length === 1 && nameInput) {
              const stem = checked[0].replace(/\.(esp|esm|esl)$/i, "");
              nameInput.value = `${stem}_CN_Voice.7z`;
            }
          });
          const sp = document.createElement("span");
          sp.textContent = p.name;
          const cnt = document.createElement("span");
          cnt.className = "plugin-count";
          cnt.textContent = `${p.count} .fuz`;
          lbl.append(cb, sp, cnt);
          box.appendChild(lbl);
        });
        if (plugins.length === 1) {
          const stem = plugins[0].name.replace(/\.(esp|esm|esl)$/i, "");
          document.getElementById("export-archive-name").value = `${stem}_CN_Voice.7z`;
        }
      }
    } catch {
      box.innerHTML = "<span class='field-hint'>将导出全部已生成语音插件。</span>";
    }
  }
  document.getElementById("export-archive-name").focus();
}

function closeExportModal() {
  document.getElementById("export-modal").classList.add("hidden");
}

document.getElementById("btn-export-archive").addEventListener("click", openExportModal);
document.getElementById("btn-preview-export").addEventListener("click", openExportModal);
document.getElementById("btn-export-cancel").addEventListener("click", closeExportModal);

document.getElementById("btn-export-confirm").addEventListener("click", async () => {
  const mo2 = state.config.mo2_path || document.getElementById("mo2-path").value.trim();
  const customName = document.getElementById("export-archive-name").value.trim();
  const statusEl = document.getElementById("export-modal-status");
  const btn = document.getElementById("btn-export-confirm");
  const box = document.getElementById("export-plugins-box");
  let selectedPlugins = null;
  if (box) {
    const allCbs = [...box.querySelectorAll("input[type=checkbox]")];
    const checkedCbs = allCbs.filter(c => c.checked);
    if (allCbs.length > 0 && checkedCbs.length === 0) {
      statusEl.textContent = "⚠ 请至少勾选一个要打包的插件。";
      return;
    }
    if (allCbs.length > 0 && checkedCbs.length < allCbs.length) {
      selectedPlugins = checkedCbs.map(c => c.value);
    }
  }
  btn.disabled = true;
  statusEl.textContent = "⏳ 正在调用 7-Zip 压缩打包语音文件，请稍候…";

  try {
    const res = await fetch("/api/pack_archive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mo2_path: mo2, archive_name: customName, plugins: selectedPlugins, approved_only: document.getElementById("approved-only").checked }),
    });
    const data = await res.json();
    if (res.ok && data.ok) {
      const changed = (data.skipped_changed || []).length;
      const msg = `✅ 已成功导出语音包：${data.archive_path}` +
        (changed ? `（${changed} 条在通过后被重新生成，未导出，请复核）` : "");
      const outerStatus = document.getElementById("export-status");
      if (outerStatus) outerStatus.textContent = msg;
      showToast(msg, 6500);
      closeExportModal();
    } else {
      statusEl.textContent = `❌ 打包失败：${data.message || res.statusText}`;
    }
  } catch (err) {
    statusEl.textContent = `❌ 打包请求异常：${err}`;
  } finally {
    btn.disabled = false;
  }
});

// ---------- Export Interactive Comparison HTML Showcase ----------
async function exportComparisonShowcase(triggerBtn) {
  const mo2 = state.config.mo2_path || document.getElementById("mo2-path").value.trim();
  if (!mo2) {
    showToast("⚠ " + t("preview.alert_mo2_first"));
    return;
  }
  if (triggerBtn) triggerBtn.disabled = true;
  showToast("⏳ 正在解码双语音频并构建对比试听网页…", 4000);
  try {
    const res = await fetch("/api/export_showcase", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mo2_path: mo2 }),
    });
    const data = await res.json();
    if (res.ok && data.ok) {
      const msg = `✅ 已生成交互式对比试听网页（共 ${data.item_count} 条）：${data.html_path}`;
      const outerStatus = document.getElementById("export-status");
      if (outerStatus) outerStatus.textContent = msg;
      showToast(msg, 7500);
    } else {
      showToast(`❌ 导出失败：${data.message || res.statusText}`, 5500);
    }
  } catch (err) {
    showToast(`❌ 请求异常：${err}`, 5500);
  } finally {
    if (triggerBtn) triggerBtn.disabled = false;
  }
}

["btn-preview-showcase", "btn-complete-showcase"].forEach(btnId => {
  const el = document.getElementById(btnId);
  if (el) el.addEventListener("click", () => exportComparisonShowcase(el));
});

// ---------- Voice Designer (From-Scratch Character Voice Design) ----------
function syncDesignedVoiceDropdowns() {
  const voices = state.vdLibrary || [];
  const vlSel = document.getElementById("vl-designed-select");
  if (vlSel) {
    const prev = vlSel.value;
    vlSel.innerHTML = "";
    if (!voices.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "（声线库暂无角色，请先点击右侧「去设计新声线」）";
      vlSel.appendChild(opt);
    } else {
      voices.forEach(v => {
        const opt = document.createElement("option");
        opt.value = v.voice_id;
        opt.textContent = `${v.name} (${v.duration ? Number(v.duration).toFixed(1) + "s · " : ""}${v.designer_engine})`;
        vlSel.appendChild(opt);
      });
      if (prev && voices.some(v => v.voice_id === prev)) vlSel.value = prev;
    }
  }

  const stSel = document.getElementById("studio-designed-select");
  if (stSel) {
    const prev = stSel.value;
    stSel.innerHTML = `<option value="">— 使用右侧本地参考音频文件或录音目录 —</option>`;
    voices.forEach(v => {
      const opt = document.createElement("option");
      opt.value = v.voice_id;
      opt.textContent = `🎨 ${v.name} (${v.designer_engine})`;
      stSel.appendChild(opt);
    });
    if (prev && voices.some(v => v.voice_id === prev)) stSel.value = prev;
  }
}

async function refreshVoiceDesignLibrary() {
  try {
    const res = await fetch("/api/voice_design/library");
    const data = await res.json();
    if (res.ok && data.ok) {
      state.vdLibrary = data.voices || [];
      syncDesignedVoiceDropdowns();
      renderVoiceDesignLibrary();
    }
  } catch {}
}

async function initVoiceDesigner() {
  try {
    const [pRes] = await Promise.all([
      fetch("/api/voice_design/presets"),
      refreshVoiceDesignLibrary(),
    ]);
    const pData = await pRes.json();
    if (pRes.ok && pData.ok) {
      state.vdArchetypes = pData.archetypes || [];
      const engSel = document.getElementById("vd-engine");
      if (engSel && pData.preferred_designer) {
        engSel.value = pData.preferred_designer;
      }
      renderVoiceDesignArchetypes();
      if (!document.getElementById("vd-prompt").value.trim() && state.vdArchetypes.length) {
        selectVoiceDesignArchetype(state.vdArchetypes[0]);
      }
    }
  } catch (err) {
    console.warn("Voice designer init warning:", err);
  }
}

function selectVoiceDesignArchetype(arch) {
  state.vdSelectedArchetype = arch.id;
  document.getElementById("vd-prompt").value = arch.design_prompt || "";
  document.getElementById("vd-anchor").value = arch.anchor_text || "";
  document.getElementById("vd-rec-control").value = arch.recommended_control || "";
  document.querySelectorAll("#vd-archetype-grid .vd-chip").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.archId === arch.id);
  });
}

function renderVoiceDesignArchetypes() {
  const grid = document.getElementById("vd-archetype-grid");
  if (!grid) return;
  grid.innerHTML = "";
  (state.vdArchetypes || []).forEach(arch => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "vd-chip" + (state.vdSelectedArchetype === arch.id ? " active" : "");
    btn.dataset.archId = arch.id;
    const title = document.createElement("span");
    title.className = "vd-chip-title";
    title.textContent = CURRENT_LANG === "en" ? arch.name_en : arch.name_zh;
    const sub = document.createElement("span");
    sub.className = "vd-chip-sub";
    sub.textContent = CURRENT_LANG === "en" ? arch.name_zh : arch.name_en;
    btn.append(title, sub);
    btn.addEventListener("click", () => selectVoiceDesignArchetype(arch));
    grid.appendChild(btn);
  });
}

function renderVoiceDesignCandidates() {
  const wrap = document.getElementById("vd-candidates-wrap");
  const list = document.getElementById("vd-candidates-list");
  if (!wrap || !list) return;
  list.innerHTML = "";
  if (!state.vdCandidates.length) {
    wrap.classList.add("hidden");
    return;
  }
  wrap.classList.remove("hidden");
  const curArch = (state.vdArchetypes || []).find(a => a.id === state.vdSelectedArchetype);

  state.vdCandidates.forEach(cand => {
    const card = document.createElement("div");
    card.className = "vd-candidate-card";

    const top = document.createElement("div");
    top.className = "vd-cand-top";

    const left = document.createElement("div");
    left.style.display = "flex";
    left.style.alignItems = "center";
    left.style.gap = "0.55rem";

    const playBtn = document.createElement("button");
    playBtn.type = "button";
    playBtn.className = "play-btn";
    playBtn.textContent = "▶";
    playBtn.addEventListener("click", () => playAudio(cand.wav_path, playBtn));

    const label = document.createElement("strong");
    label.textContent = `候选 #${cand.take_index} (Seed ${cand.seed})`;
    left.append(playBtn, label);

    const meta = document.createElement("span");
    meta.className = "vd-cand-meta";
    const dur = cand.acoustics && cand.acoustics.duration ? `${cand.acoustics.duration}s` : "";
    const dbfs = cand.acoustics && cand.acoustics.dbfs != null ? `${cand.acoustics.dbfs} dB` : "";
    meta.textContent = [dur, dbfs].filter(Boolean).join(" · ");
    top.append(left, meta);

    const actions = document.createElement("div");
    actions.className = "vd-cand-actions";

    const nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.className = "text-input";
    const baseName = curArch ? curArch.name_zh : "天际原创角色";
    nameInput.value = `${baseName}_S${cand.seed}`;

    const saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.className = "btn-primary btn-sm";
    saveBtn.textContent = "★ 定妆入库";
    saveBtn.addEventListener("click", async () => {
      saveBtn.disabled = true;
      try {
        const res = await fetch("/api/voice_design/library", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            wav_path: cand.wav_path,
            name: nameInput.value.trim() || baseName,
            designer_engine: cand.designer_engine,
            design_prompt: cand.design_prompt,
            anchor_text: cand.anchor_text,
            archetype_id: cand.archetype_id || state.vdSelectedArchetype || "",
            recommended_control: document.getElementById("vd-rec-control").value.trim(),
            recommended_fx: curArch ? curArch.recommended_fx : "none",
            seed: cand.seed,
          }),
        });
        const data = await res.json();
        if (res.ok && data.ok) {
          showToast(`✅ 已定妆存入声线库：${data.voice.name}`);
          await refreshVoiceDesignLibrary();
        } else {
          showToast(`❌ 保存失败：${data.message || res.statusText}`);
        }
      } finally {
        saveBtn.disabled = false;
      }
    });

    actions.append(nameInput, saveBtn);
    card.append(top, actions);
    list.appendChild(card);
  });
}

function renderVoiceDesignLibrary() {
  const list = document.getElementById("vd-library-list");
  const cnt = document.getElementById("vd-library-count");
  if (!list) return;
  const voices = state.vdLibrary || [];
  if (cnt) cnt.textContent = String(voices.length);
  list.innerHTML = "";
  if (!voices.length) {
    const empty = document.createElement("div");
    empty.className = "empty-hint";
    empty.textContent = t("designer.library_empty");
    list.appendChild(empty);
    return;
  }

  voices.forEach(v => {
    const row = document.createElement("div");
    row.className = "vd-library-row";

    const playBtn = document.createElement("button");
    playBtn.type = "button";
    playBtn.className = "play-btn";
    playBtn.textContent = "▶";
    playBtn.addEventListener("click", () => playAudio(v.wav_path, playBtn));

    const info = document.createElement("div");
    const title = document.createElement("div");
    title.className = "vd-lib-title";
    title.innerHTML = `${escapeHtml(v.name)} <span class="pill pill-indigo">${escapeHtml(v.designer_engine)}</span>`
      + `<span class="vd-cand-meta">${v.duration ? Number(v.duration).toFixed(1) + "s" : ""} · ${v.dbfs != null ? v.dbfs + " dB" : ""}</span>`;
    const sub = document.createElement("div");
    sub.className = "vd-lib-sub";
    sub.textContent = v.design_prompt || "";
    sub.title = v.design_prompt || "";
    info.append(title, sub);

    const actions = document.createElement("div");
    actions.className = "vd-lib-actions";

    const useStudioBtn = document.createElement("button");
    useStudioBtn.type = "button";
    useStudioBtn.className = "btn-secondary btn-sm";
    useStudioBtn.textContent = "→ 新台词工坊";
    useStudioBtn.addEventListener("click", () => {
      syncDesignedVoiceDropdowns();
      const stSel = document.getElementById("studio-designed-select");
      if (stSel) stSel.value = v.voice_id;
      const stCtrl = document.getElementById("studio-control");
      if (stCtrl && v.recommended_control) stCtrl.value = v.recommended_control;
      showStep("step-studio");
    });

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "take-del-btn";
    delBtn.textContent = "×";
    delBtn.title = "从声线库移除";
    delBtn.addEventListener("click", async () => {
      if (!confirm(`确认从专属声线库删除「${v.name}」吗？`)) return;
      await fetch("/api/voice_design/library", {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ voice_id: v.voice_id }),
      });
      await refreshVoiceDesignLibrary();
    });

    actions.append(useStudioBtn, delBtn);
    row.append(playBtn, info, actions);
    list.appendChild(row);
  });
}

const vdCastBtn = document.getElementById("btn-vd-cast");
if (vdCastBtn) {
  vdCastBtn.addEventListener("click", async () => {
    const statusEl = document.getElementById("vd-status");
    const promptVal = document.getElementById("vd-prompt").value.trim();
    if (!promptVal) {
      statusEl.textContent = "⚠ 请先选择角色原型或输入声线特征描述。";
      return;
    }
    vdCastBtn.disabled = true;
    statusEl.textContent = "⏳ 正在调用本地语音设计模型从头塑造候选声线（首次唤醒约需 20–30 秒）…";
    try {
      const res = await fetch("/api/voice_design/cast", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          design_prompt: promptVal,
          anchor_text: document.getElementById("vd-anchor").value.trim(),
          designer_engine: document.getElementById("vd-engine").value,
          num_takes: parseInt(document.getElementById("vd-takes").value, 10) || 3,
          base_seed: parseInt(document.getElementById("vd-seed").value, 10) || 42,
          archetype_id: state.vdSelectedArchetype || "",
        }),
      });
      const data = await res.json();
      if (!res.ok || !data.ok) {
        statusEl.textContent = `❌ 生成失败：${data.message || res.statusText}`;
        return;
      }
      state.vdCandidates = data.candidates || [];
      renderVoiceDesignCandidates();
      statusEl.textContent = `✅ 已生成 ${state.vdCandidates.length} 组原创角色声线（模型: ${data.designer_engine}）`;
      if (state.vdCandidates[0]) playAudio(state.vdCandidates[0].wav_path);
    } catch (err) {
      statusEl.textContent = `❌ 请求异常：${err}`;
    } finally {
      vdCastBtn.disabled = false;
    }
  });
}

const studioDesignedSel = document.getElementById("studio-designed-select");
if (studioDesignedSel) {
  studioDesignedSel.addEventListener("change", () => {
    const picked = state.vdLibrary.find(v => v.voice_id === studioDesignedSel.value);
    const ctrlEl = document.getElementById("studio-control");
    if (picked && picked.recommended_control && ctrlEl && !ctrlEl.value.trim()) {
      ctrlEl.value = picked.recommended_control;
    }
  });
}

// ---------- Voice Studio ----------
document.getElementById("btn-studio-run").addEventListener("click", async () => {
  const btn = document.getElementById("btn-studio-run");
  const outBox = document.getElementById("studio-result");
  btn.disabled = true;
  outBox.classList.remove("hidden");
  outBox.textContent = "⏳ 正在批量合成新台词并生成 Runalip 口型与 FUZ 文件…";

  try {
    const designedSel = document.getElementById("studio-designed-select");
    const ctrlInput = document.getElementById("studio-control");
    const res = await fetch("/api/studio/synthesize", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        plugin: document.getElementById("studio-plugin").value.trim(),
        voice_type: document.getElementById("studio-voicetype").value.trim(),
        designed_voice_id: designedSel ? designedSel.value : "",
        reference_path: document.getElementById("studio-ref").value.trim(),
        control: ctrlInput ? ctrlInput.value.trim() : "",
        output_dir: document.getElementById("studio-outdir").value.trim(),
        lines_text: document.getElementById("studio-lines").value,
        engine: state.config.tts_engine,
      }),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      outBox.textContent = `❌ 失败：\n${data.message || res.statusText}`;
    } else {
      const errs = (data.results || []).filter(r => !r.ok).map(r => `${r.file_name}: ${r.error}`);
      outBox.textContent = `✅ 完成：成功生成 ${data.succeeded}/${data.total} 条 .fuz 语音（目录：${data.output_dir}）` +
        (data.batch_plan ? "\n"+describeBatch(data.batch_plan) : "") +
        (errs.length ? `\n失败项：${errs.join("；")}` : "");
    }
  } catch (err) {
    outBox.textContent = `❌ 请求异常：${err}`;
  } finally {
    btn.disabled = false;
  }
});

// ---------- Step 4: Start & Processing ----------
function resetProgressUI() {
  document.getElementById("process-log").innerHTML = "";
  document.getElementById("verified-count").textContent = "";
  document.getElementById("progress-fill").style.width = "0%";
  document.getElementById("progress-bar").value = 0;
  document.getElementById("progress-percent-big").textContent = "0.0%";
  document.getElementById("kpi-proc-count").textContent = "0 / 0";
  document.getElementById("kpi-proc-speed").textContent = "—";
  document.getElementById("kpi-proc-elapsed").textContent = "00:00";
  document.getElementById("kpi-proc-eta").textContent = "—";
  renderPhase("prepare");
}

document.getElementById("btn-start-process").addEventListener("click", () => {
  state.processing = true;
  resetProgressUI();
  socket.emit("start_process", {
    mo2_path: state.config.mo2_path,
    csv_path: state.config.csv_path,
    selected_mod_names: Array.from(state.selectedLoose),
    selected_vanilla_bsas: Array.from(state.selectedVanilla),
    selected_bsa_mod_names: Array.from(state.selectedBsa),
    selected_dbvo_mod_names: Array.from(state.selectedDbvo),
    selected_fx_mod_names: Array.from(state.selectedFx),
    per_file_selections: state.perFileSelections,
  });
  showStep("step-process");
});

const STAGE_ORDER = ["prepare", "generate", "lip", "pack"];

function renderPhase(phase_name) {
  const key = `phase.${phase_name}`;
  const dictHas = (I18N[CURRENT_LANG] && I18N[CURRENT_LANG][key]) || (I18N.zh && I18N.zh[key]);
  document.getElementById("phase-indicator").textContent = dictHas ? t(key) : phase_name;

  let mapped = "prepare";
  if (phase_name === "generate") mapped = "generate";
  else if (phase_name === "lip") mapped = "lip";
  else if (phase_name === "pack" || phase_name === "deploy") mapped = "pack";

  const curIdx = STAGE_ORDER.indexOf(mapped);
  document.querySelectorAll("#pipeline-stages .stage-node").forEach((node, idx) => {
    node.classList.toggle("active", idx === curIdx);
    node.classList.toggle("done", idx < curIdx);
  });
}

socket.on("phase_change", ({ phase_name }) => {
  state.lastPhase = phase_name;
  renderPhase(phase_name);
});

function renderProgress(p) {
  const pct = Math.max(0, Math.min(100, Number(p.percent) || 0));
  document.getElementById("progress-bar").value = pct;
  document.getElementById("progress-fill").style.width = `${pct.toFixed(1)}%`;
  document.getElementById("progress-percent-big").textContent = `${pct.toFixed(1)}%`;

  document.getElementById("kpi-proc-count").textContent = `${p.current} / ${p.total}`;
  document.getElementById("kpi-proc-elapsed").textContent = p.elapsed || "00:00";
  document.getElementById("kpi-proc-eta").textContent = p.eta_display || "—";
  document.getElementById("kpi-proc-speed").textContent = p.files_per_minute
    ? t("step4.speed_unit", { fpm: p.files_per_minute.toFixed(1) })
    : "—";

  let meta = t("step4.progress_meta", {
    current: p.current,
    total: p.total,
    percent: pct.toFixed(1),
    elapsed: p.elapsed,
    eta: p.eta_display,
  });
  if (p.files_per_minute) {
    meta += t("step4.progress_speed", { fpm: p.files_per_minute.toFixed(1) });
  }
  document.getElementById("progress-meta").textContent = meta;
}

socket.on("progress", (p) => {
  state.lastProgress = p;
  if (p.phase) renderPhase(p.phase);
  renderProgress(p);
  const log = document.getElementById("process-log");
  const line = document.createElement("div");
  line.textContent = `[${p.phase}] ${p.plugin}/${p.voice_type}/${p.file_name}`;
  log.appendChild(line);
  while (log.children.length > 500) log.removeChild(log.firstChild);
  log.scrollTop = log.scrollHeight;
});

socket.on("paused", ({ completed, total }) => {
  state.processing = false;
  showToast(t("step4.paused_alert", { completed, total }), 6000);
  showStep("step-config");
});

socket.on("pause_acknowledged", () => showToast(t("step4.stopping_alert"), 6000));

socket.on("job_running", ({ plan }) => {
  if (state.processing) return;
  state.processing = true;
  resetProgressUI();
  if (plan) renderPlan(plan);
  showStep("step-process");
});

socket.on("cancelled", () => {
  state.processing = false;
  showToast(t("step4.cancelled_alert"));
  showStep("step-config");
});

document.getElementById("btn-pause").addEventListener("click", () => {
  if (confirm(t("step4.confirm_pause"))) socket.emit("pause");
});

document.getElementById("btn-cancel").addEventListener("click", () => {
  if (confirm(t("step4.confirm_cancel"))) socket.emit("cancel");
});

function renderComplete(payload) {
  const { generated, skipped_error, skipped_existing, recovered, output_dir } = payload;
  let html = `<p>${t("step5.summary", { generated, skippedError: skipped_error })}</p>`;
  if (skipped_existing) html += `<p>${t("step5.skipped_existing", { n: skipped_existing })}</p>`;
  const perf = payload.performance;
  if (perf) html += "<p>"+(CURRENT_LANG==="zh"?"干声复用 ":"Dry hits ")+perf.dry_hits+
    " · TTS × "+perf.tts_calls+" · "+perf.wall_seconds+" s"+
    (perf.tts_p95!=null?" · P95 "+perf.tts_p95+" s":"")+"</p>";
  if (recovered) html += `<p>${t("step5.recovered", { n: recovered })}</p>`;
  html += `<p>${t("step5.output", { outputDir: escapeHtml(output_dir || "") })}</p>`;
  document.getElementById("complete-summary").innerHTML = html;
}

socket.on("verified", ({done,total})=>{
  const label=document.getElementById("verified-count");
  if(label)label.textContent=(CURRENT_LANG==="zh"?"已封装校验 ":"Verified ")+done+" / "+total;
});

socket.on("work_planned", renderPlan);

function renderPlan({ total, todo, verified, skipped_existing, engine, batch_plan, eta_display }) {
  document.getElementById("kpi-proc-eta").textContent=eta_display||"—";
  const log = document.getElementById("process-log");
  const line = document.createElement("div");
  line.textContent = t("step4.plan_line", { engine, todo, total, skipped: skipped_existing }) + (batch_plan ? " · "+describeBatch(batch_plan) : "");
  document.getElementById("verified-count").textContent =
    (CURRENT_LANG==="zh"?"已封装校验 ":"Verified ")+(verified ?? total-todo)+" / "+total;
  log.appendChild(line);
}

socket.on("complete", (payload) => {
  state.processing = false;
  state.lastComplete = payload;
  renderComplete(payload);
  showStep("step-complete");
  if (payload.verified_keys?.length) {
    Director.nextBatch(payload.verified_keys);
    openPreviewWorkspace(state.config.mo2_path, state.config.csv_path);
  }
});

socket.on("error", ({ message, recoverable }) => {
  state.processing = false;
  setScanLoading(false);
  setBuildListLoading(false);
  showToast("❌ " + t("error.generic", { message }), 6500);
  if (!recoverable) showStep("step-config");
});

// ---------- Resume Prompt & Global Modal Keyboard Close ----------
function checkResumeOnMo2PathReady() {
  if (!state.config.mo2_path) return;
  socket.emit("check_resume", { mo2_path: state.config.mo2_path });
}

function renderResume(payload) {
  const { completed, total, paused_at } = payload;
  document.getElementById("resume-details").textContent = t("modal.resume.details", {
    completed,
    total,
    pausedAt: paused_at || t("modal.resume.unknown_time"),
  });
}

socket.on("resume_prompt", (payload) => {
  state.lastResumeDetails = payload;
  renderResume(payload);
  document.getElementById("resume-modal").classList.remove("hidden");
});

socket.on("no_resume", () => {
  state.lastResumeDetails = null;
  document.getElementById("resume-modal").classList.add("hidden");
});

document.getElementById("btn-resume-continue").addEventListener("click", () => {
  document.getElementById("resume-modal").classList.add("hidden");
  state.processing = true;
  resetProgressUI();
  socket.emit("start_process", {
    mo2_path: state.config.mo2_path,
    csv_path: state.config.csv_path,
    selected_mod_names: [],
    selected_vanilla_bsas: [],
    selected_bsa_mod_names: [],
    per_file_selections: {},
    resume: true,
  });
  showStep("step-process");
});

document.getElementById("btn-resume-fresh").addEventListener("click", () => {
  socket.emit("cancel", { mo2_path: state.config.mo2_path });
  document.getElementById("resume-modal").classList.add("hidden");
});

// Allow Esc or backdrop click to dismiss modals safely
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!document.getElementById("voicelab-modal").classList.contains("hidden")) {
    document.getElementById("voicelab-modal").classList.add("hidden");
  } else if (!document.getElementById("export-modal").classList.contains("hidden")) {
    closeExportModal();
  } else if (!document.getElementById("edit-modal").classList.contains("hidden") && !document.getElementById("btn-regen-confirm").disabled) {
    closeEditModal();
  }
});

["voicelab-modal", "export-modal", "edit-modal"].forEach(modalId => {
  const el = document.getElementById(modalId);
  el.addEventListener("click", (e) => {
    if (e.target !== el) return;
    if (modalId === "edit-modal" && document.getElementById("btn-regen-confirm").disabled) return;
    el.classList.add("hidden");
  });
});

// ---------- Init ----------
(async function boot() {
  try {
    const savedTheme = localStorage.getItem("icv_theme");
    applyTheme(savedTheme === "dark" ? "dark" : "light");
    state.guideCollapsed = localStorage.getItem("icv_hide_guide") === "1";
  } catch {}

  await loadI18n();
  let initialLang = null;
  try { initialLang = localStorage.getItem("lang"); } catch {}
  if (!initialLang) {
    try {
      const peek = await fetch("/api/config").then(r => r.json());
      if (peek && (peek.language === "en" || peek.language === "zh")) initialLang = peek.language;
    } catch {}
  }
  CURRENT_LANG = initialLang === "en" ? "en" : "zh";
  document.querySelectorAll("#lang-toggle button").forEach(b => {
    b.classList.toggle("active", b.dataset.lang === CURRENT_LANG);
  });
  applyI18n();

  const enginesPromise = loadEngines();
  await loadConfig();
  await enginesPromise;
  applyEngineAvailability();
  runDoctor(false);
  refreshVoiceDesignLibrary();
  if (!state.config.mo2_path) {
    detectMo2Instances(true);
  }
  // The server may already have reported a running batch.
  if (!state.processing) showStep("step-config");
})();
