"use strict";

const socket = io();
const state = {
  config: { mo2_path: "", csv_path: "", tts_engine: "voxcpm", language: "zh", installed_engines: [] },
  scanResult: null,
  selectedVanilla: new Set(),
  selectedLoose: new Set(),
  selectedBsa: new Set(),
  voiceItems: [],
  perFileSelections: {}, // stem -> "skip" | "force" | "default"
  processing: false,
  engines: null,           // { indextts2, qwen, fish, voxcpm } -> bool
  lastProgress: null,      // cached progress payload for re-render on language change
  lastPhase: null,         // last phase_name received
  lastComplete: null,      // cached complete payload
  lastReviewSummary: null, // cached counts for review summary
  lastPreviewSummary: null,
  lastResumeDetails: null,
};

let I18N = { zh: {}, en: {} };
let CURRENT_LANG = "zh";

async function loadI18n() {
  try {
    const res = await fetch("/i18n.json");
    I18N = await res.json();
  } catch (err) {
    console.error("Failed to load /i18n.json — falling back to raw keys.", err);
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
    // format: "title:step1.tooltip;placeholder:step1.csv_ph"
    const spec = el.getAttribute("data-i18n-attr");
    spec.split(";").forEach(pair => {
      const [attr, key] = pair.split(":");
      if (attr && key) el.setAttribute(attr.trim(), t(key.trim()));
    });
  });
  // Update <html lang="..."> for accessibility.
  document.documentElement.lang = CURRENT_LANG === "en" ? "en" : "zh";
}

async function setLang(lang) {
  CURRENT_LANG = (lang === "en") ? "en" : "zh";
  try { localStorage.setItem("lang", CURRENT_LANG); } catch {}
  applyI18n();
  // Re-render dynamic content built from string concatenation so it flips too.
  rerenderDynamic();
  // Persist to backend (best effort).
  try {
    const cfg = { ...(state.config || {}) };
    cfg.language = CURRENT_LANG;
    state.config = cfg;
    await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(cfg),
    });
  } catch {}
}

function rerenderDynamic() {
  // Stepper text comes from i18n keys → re-render with current active step.
  const active = document.querySelector(".step.active");
  if (active) renderStepper(active.id);
  // Engine disabled tooltips depend on i18n.
  applyEngineAvailability();
  // Mod selection group stats include translated count text.
  if (state.scanResult) updateAllGroupStats();
  // Voice list / preview / review summaries.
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
  // Phase + progress + complete + resume.
  if (state.lastPhase) renderPhase(state.lastPhase);
  if (state.lastProgress) renderProgress(state.lastProgress);
  if (state.lastComplete) renderComplete(state.lastComplete);
  if (state.lastResumeDetails) renderResume(state.lastResumeDetails);
}

// ---------- Step routing ----------
function showStep(id) {
  document.querySelectorAll(".step").forEach(s => s.classList.remove("active"));
  document.getElementById(id).classList.add("active");
  renderStepper(id);
}

const STEPS = [
  { id: "step-config", key: "stepper.configure" },
  { id: "step-mods", key: "stepper.select_mods" },
  { id: "step-review", key: "stepper.review_files" },
  { id: "step-process", key: "stepper.processing" },
  { id: "step-complete", key: "stepper.complete" },
];

function renderStepper(activeId) {
  const nav = document.getElementById("stepper");
  nav.innerHTML = "";
  STEPS.forEach(s => {
    const span = document.createElement("span");
    span.className = "stepper-item" + (s.id === activeId ? " active" : "");
    span.textContent = t(s.key);
    nav.appendChild(span);
  });
}

// ---------- Step 1: Configuration ----------
async function loadConfig() {
  const res = await fetch("/api/config");
  state.config = await res.json();
  document.getElementById("mo2-path").value = state.config.mo2_path || "";
  document.getElementById("csv-path").value = state.config.csv_path || "";
  document.getElementById("tts-engine").value = state.config.tts_engine || "voxcpm";
  // Language is handled separately during boot — don't overwrite CURRENT_LANG here.
  checkResumeOnMo2PathReady();
}

async function saveConfig() {
  const body = {
    mo2_path: document.getElementById("mo2-path").value.trim(),
    csv_path: document.getElementById("csv-path").value.trim(),
    tts_engine: document.getElementById("tts-engine").value,
    language: CURRENT_LANG,
  };
  state.config = body;
  await fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

document.getElementById("btn-scan").addEventListener("click", async () => {
  await saveConfig();
  socket.emit("start_scan", state.config);
});

// Persist engine on change. If a batch is already running, surface a toast so
// the user understands the switch lands on the next batch, not the current one.
document.getElementById("tts-engine").addEventListener("change", async () => {
  await saveConfig();
  if (state.processing) {
    showToast(t("toast.engine_switch_pending"));
  }
});

// ---------- Engine availability (from /api/engines) ----------
async function loadEngines() {
  try {
    const res = await fetch("/api/engines");
    state.engines = await res.json();
  } catch (err) {
    console.warn("Failed to load /api/engines — assuming all engines installed.", err);
    state.engines = { indextts2: true, qwen: true, fish: true, voxcpm: true };
  }
  applyEngineAvailability();
}

function applyEngineAvailability() {
  if (!state.engines) return;
  const select = document.getElementById("tts-engine");
  const tooltip = t("step1.engine_disabled_tooltip");
  let anyInstalled = false;
  let firstInstalledValue = null;
  for (const opt of select.options) {
    const installed = !!state.engines[opt.value];
    opt.disabled = !installed;
    if (installed) {
      opt.removeAttribute("title");
      anyInstalled = true;
      if (firstInstalledValue === null) firstInstalledValue = opt.value;
    } else {
      opt.setAttribute("title", tooltip);
    }
  }
  // If the currently selected engine is uninstalled, fall back.
  const selected = select.value;
  const selectedInstalled = state.engines[selected];
  if (!selectedInstalled) {
    if (firstInstalledValue) {
      select.value = firstInstalledValue;
    } else {
      // None installed → keep VoxCPM2 selected but surface a warning.
      select.value = "voxcpm";
      showToast(t("step1.engine_fallback_warning"));
    }
    // Persist the fallback to the backend.
    saveConfig().catch(() => {});
  } else if (!anyInstalled) {
    showToast(t("step1.engine_fallback_warning"));
  }
}

// ---------- Toast (lightweight, no external library) ----------
function showToast(message, timeoutMs = 4500) {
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
  // Force reflow before adding the visible class so the transition runs.
  // eslint-disable-next-line no-unused-expressions
  toast.offsetHeight;
  toast.classList.add("visible");
  setTimeout(() => {
    toast.classList.remove("visible");
    setTimeout(() => toast.remove(), 400);
  }, timeoutMs);
}

// ---------- Language toggle wiring ----------
document.querySelectorAll("#lang-toggle button").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#lang-toggle button").forEach(b =>
      b.classList.toggle("active", b === btn));
    setLang(btn.dataset.lang);
  });
});

// ---------- Step 2: Mod selection ----------
socket.on("scan_result", (payload) => {
  state.scanResult = payload;
  renderMods();
  showStep("step-mods");
});

const GROUP_SELECTION_SETS = {
  vanilla: () => state.selectedVanilla,
  loose: () => state.selectedLoose,
  bsa: () => state.selectedBsa,
};

function renderMods() {
  const data = state.scanResult;
  document.getElementById("group-vanilla").innerHTML = "";
  document.getElementById("group-loose").innerHTML = "";
  document.getElementById("group-bsa").innerHTML = "";

  data.vanilla_bsas.forEach(v => {
    const row = modRowNoCoverage(v.name, "vanilla", state.selectedVanilla);
    document.getElementById("group-vanilla").appendChild(row);
  });
  data.loose_audio_mods.forEach(m => {
    state.selectedLoose.add(m.name);  // auto-check
    document.getElementById("group-loose").appendChild(modRow(m, "loose", state.selectedLoose, true));
  });
  data.bsa_only_mods.forEach(m => {
    document.getElementById("group-bsa").appendChild(modRow(m, "bsa", state.selectedBsa, false));
  });
  updateAllGroupStats();
}

function modRow(mod, group, selectionSet, autoChecked) {
  const div = document.createElement("div");
  div.className = "mod-row";
  div.dataset.group = group;
  div.dataset.modName = mod.name;
  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.checked = autoChecked;
  cb.addEventListener("change", () => {
    if (cb.checked) selectionSet.add(mod.name);
    else selectionSet.delete(mod.name);
    updateGroupStats(group);
  });

  const name = document.createElement("span");
  name.className = "mod-name";
  name.textContent = mod.name;

  const count = document.createElement("span");
  count.textContent = mod.voice_count
    ? t("step2.count.voices", { n: mod.voice_count })
    : t("step2.count.bsa", { n: mod.bsa_count });
  count.style.color = "#666";
  count.style.fontSize = ".85rem";

  const cov = document.createElement("span");
  cov.className = "coverage-badge ";
  if (mod.coverage_total === 0) {
    cov.textContent = "—";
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

  div.append(cb, name, count, cov);
  return div;
}

function modRowNoCoverage(name, group, selectionSet) {
  const div = document.createElement("div");
  div.className = "mod-row";
  div.dataset.group = group;
  div.dataset.modName = name;
  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.addEventListener("change", () => {
    if (cb.checked) selectionSet.add(name);
    else selectionSet.delete(name);
    updateGroupStats(group);
  });
  const label = document.createElement("span");
  label.className = "mod-name";
  label.textContent = name;
  div.append(cb, label);
  return div;
}

function groupContainer(group) {
  return document.getElementById(`group-${group}`);
}

function setGroupSelection(group, selected) {
  const container = groupContainer(group);
  if (!container) return;
  const selectionSet = GROUP_SELECTION_SETS[group]();
  container.querySelectorAll(".mod-row").forEach(row => {
    if (row.style.display === "none") return;  // skip filtered-out rows
    const cb = row.querySelector("input[type=checkbox]");
    const modName = row.dataset.modName;
    if (cb.checked !== selected) {
      cb.checked = selected;
      if (selected) selectionSet.add(modName);
      else selectionSet.delete(modName);
    }
  });
  updateGroupStats(group);
}

function updateGroupStats(group) {
  const container = groupContainer(group);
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

function updateAllGroupStats() {
  ["vanilla", "loose", "bsa"].forEach(updateGroupStats);
}

document.querySelectorAll(".btn-select-all").forEach(btn => {
  btn.addEventListener("click", () => setGroupSelection(btn.dataset.group, true));
});
document.querySelectorAll(".btn-deselect-all").forEach(btn => {
  btn.addEventListener("click", () => setGroupSelection(btn.dataset.group, false));
});

document.getElementById("mod-search").addEventListener("input", (e) => {
  const q = e.target.value.toLowerCase();
  document.querySelectorAll(".mod-row").forEach(row => {
    const visible = row.querySelector(".mod-name").textContent.toLowerCase().includes(q);
    row.style.display = visible ? "" : "none";
  });
  updateAllGroupStats();
});

document.getElementById("btn-review").addEventListener("click", () => {
  socket.emit("build_voice_list", {
    mo2_path: state.config.mo2_path,
    csv_path: state.config.csv_path,
    selected_mod_names: Array.from(state.selectedLoose),
    selected_vanilla_bsas: Array.from(state.selectedVanilla),
    selected_bsa_mod_names: Array.from(state.selectedBsa),
  });
});

// ---------- Init ----------
(async function boot() {
  await loadI18n();

  // Initial language: localStorage > config.language (from a quick peek) > "zh".
  let initialLang = null;
  try { initialLang = localStorage.getItem("lang"); } catch {}
  if (!initialLang) {
    try {
      const peek = await fetch("/api/config").then(r => r.json());
      if (peek && (peek.language === "en" || peek.language === "zh")) {
        initialLang = peek.language;
      }
    } catch {}
  }
  CURRENT_LANG = initialLang === "en" ? "en" : "zh";
  document.querySelectorAll("#lang-toggle button").forEach(b => {
    b.classList.toggle("active", b.dataset.lang === CURRENT_LANG);
  });

  // Translate the static DOM up front so the user sees Chinese (or English)
  // before any backend round-trips.
  applyI18n();

  // Engine availability is independent of config — kick it off in parallel.
  const enginesPromise = loadEngines();

  await loadConfig();
  await enginesPromise;

  // Re-apply availability after loadConfig set the engine value.
  applyEngineAvailability();

  showStep("step-config");
})();

// ---------- Step 3: Voice review ----------
const VIRTUAL_ROW_HEIGHT = 36; // px, must match CSS voice-row height
const VIRTUAL_BUFFER = 5;      // extra rows above/below viewport

socket.on("voice_list", ({ items }) => {
  state.voiceItems = items;
  state.perFileSelections = {};
  items.forEach(it => {
    if (it.skipped) state.perFileSelections[it.stem] = "skip";
    else if (it.force_generate) state.perFileSelections[it.stem] = "force";
  });
  renderVoiceList();
  updateReviewSummary();
  showStep("step-review");
});

document.getElementById("btn-open-special").addEventListener("click", () => {
  socket.emit("open_filter_csv", { kind: "special" });
});
document.getElementById("btn-open-whitelist").addEventListener("click", () => {
  socket.emit("open_filter_csv", { kind: "whitelist" });
});
document.getElementById("btn-refresh-filter").addEventListener("click", () => {
  // Re-emit build_voice_list to reload Special.csv / Whitelist.csv after the
  // user edits them externally.
  socket.emit("build_voice_list", {
    mo2_path: state.config.mo2_path,
    csv_path: state.config.csv_path,
    selected_mod_names: Array.from(state.selectedLoose),
    selected_vanilla_bsas: Array.from(state.selectedVanilla),
    selected_bsa_mod_names: Array.from(state.selectedBsa),
  });
});

socket.on("filter_csv_opened", ({ ok, kind, message }) => {
  if (!ok) alert(t("error.open_filter_csv", { kind, message }));
});

function filteredVoiceItems() {
  const q = document.getElementById("review-search").value.toLowerCase();
  if (!q) return state.voiceItems;
  return state.voiceItems.filter(it =>
    it.stem.toLowerCase().includes(q) ||
    it.voice_type.toLowerCase().includes(q) ||
    it.plugin.toLowerCase().includes(q) ||
    (it.chinese_text || "").toLowerCase().includes(q)
  );
}

function updateReviewSummary() {
  const items = state.voiceItems;
  const userSkipped = items.filter(i => state.perFileSelections[i.stem] === "skip").length;
  // A file is dropped at generation time if user-skipped, OR filter-skipped
  // without an explicit user "force" or whitelist entry.
  const filterSkipped = items.filter(i => {
    const verdict = state.perFileSelections[i.stem];
    if (verdict === "force") return false;
    if (i.whitelisted) return false;
    return !!i.filter_skipped;
  }).length;
  const total = items.length;
  const toGen = total - userSkipped - filterSkipped;
  state.lastReviewSummary = { toGen, userSkip: userSkipped, filterSkip: filterSkipped, total };
  document.getElementById("review-summary").textContent =
    t("step3.summary", { toGen, userSkip: userSkipped, filterSkip: filterSkipped, total });
  document.getElementById("filter-summary").textContent =
    filterSkipped ? t("step3.filter_summary", { n: filterSkipped }) : "";
}

// Scroll-wheel dampening factor for virtual lists. Browser default delta
// scrolls ~3 rows per notch, which feels too jumpy on the dense voice list.
// 0.4 → ~1 row per notch; tweak here to taste.
const VIRTUAL_WHEEL_DAMPING = 0.4;

function attachDampedWheel(container) {
  if (container._dampedWheelAttached) return;
  container._dampedWheelAttached = true;
  container.addEventListener("wheel", (e) => {
    // Modifier keys / trackpad line-mode → keep native behavior.
    if (e.ctrlKey || e.shiftKey || e.altKey || e.metaKey) return;
    if (e.deltaMode !== 0) return;
    // No scroll possible — let the wheel bubble up to the page.
    if (container.scrollHeight <= container.clientHeight) return;
    // At the top scrolling up, or at the bottom scrolling down → also bubble
    // so the user is never trapped inside this widget.
    const atTop = container.scrollTop <= 0;
    const atBottom =
      container.scrollTop + container.clientHeight >= container.scrollHeight - 1;
    if (e.deltaY < 0 && atTop) return;
    if (e.deltaY > 0 && atBottom) return;
    e.preventDefault();
    container.scrollTop += e.deltaY * VIRTUAL_WHEEL_DAMPING;
  }, { passive: false });
}

// Tracks which review groups the user has expanded — survives re-renders
// (filter typing, regen events, etc.) so we don't snap them shut.
state.reviewOpenGroups = new Set();

function groupReviewItems(items) {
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
    const verdict = state.perFileSelections[it.stem];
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
  const isFiltering = !!document.getElementById("review-search").value.trim();
  const grouped = groupReviewItems(items);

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
    const pluginKey = plugin;

    const pluginEl = document.createElement("details");
    pluginEl.className = "group-plugin";
    pluginEl._items = allInPlugin;
    pluginEl._numVTs = byVT.size;
    pluginEl.open = isFiltering || state.reviewOpenGroups.has(pluginKey);
    pluginEl.addEventListener("toggle", () => {
      if (pluginEl.open) state.reviewOpenGroups.add(pluginKey);
      else state.reviewOpenGroups.delete(pluginKey);
    });

    const pluginSummary = document.createElement("summary");
    pluginSummary.innerHTML =
      `<span class="group-name">${escapeHtml(plugin)}</span>` +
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

      const vtEl = document.createElement("details");
      vtEl.className = "group-voicetype";
      vtEl._items = vtItems;
      vtEl.open = isFiltering || state.reviewOpenGroups.has(vtKey);
      vtEl.addEventListener("toggle", () => {
        if (vtEl.open) state.reviewOpenGroups.add(vtKey);
        else state.reviewOpenGroups.delete(vtKey);
      });

      const vtSummary = document.createElement("summary");
      vtSummary.innerHTML =
        `<span class="group-name">${escapeHtml(vt)}</span>` +
        `<span class="group-count">${escapeHtml(t("step3.group.vt_summary", {
          files: vtItems.length,
          gen: vCounts.gen,
          userSkip: vCounts.userSkip,
          filterSkip: vCounts.filterSkip,
        }))}</span>`;

      // Bulk-action buttons for this voice type. Stop the click from also
      // toggling the <details> open/closed state.
      const skipAll = document.createElement("button");
      skipAll.type = "button";
      skipAll.className = "btn-secondary group-action";
      skipAll.textContent = t("step3.btn_skip_all");
      skipAll.title = t("step3.btn_skip_all_tooltip");
      skipAll.addEventListener("click", (e) => {
        e.preventDefault(); e.stopPropagation();
        bulkSetReviewVerdict(vtItems, "skip");
      });
      const unskipAll = document.createElement("button");
      unskipAll.type = "button";
      unskipAll.className = "btn-secondary group-action";
      unskipAll.textContent = t("step3.btn_unskip_all");
      unskipAll.addEventListener("click", (e) => {
        e.preventDefault(); e.stopPropagation();
        bulkSetReviewVerdict(vtItems, "default");
      });
      vtSummary.append(skipAll, unskipAll);
      vtEl.appendChild(vtSummary);

      const list = document.createElement("div");
      list.className = "group-rows";
      vtItems.sort((a, b) => a.stem.localeCompare(b.stem));
      for (const it of vtItems) list.appendChild(buildVoiceRow(it));
      vtEl.appendChild(list);

      pluginEl.appendChild(vtEl);
    }
    container.appendChild(pluginEl);
  }
  attachDampedWheel(container);
}

function bulkSetReviewVerdict(items, verdict) {
  for (const it of items) {
    if (verdict === "default") delete state.perFileSelections[it.stem];
    else state.perFileSelections[it.stem] = verdict;
    // Update the row's checkbox + class in place if it's mounted.
    const row = document.querySelector(
      `#voice-list .voice-row[data-stem="${CSS.escape(it.stem)}"]`,
    );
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
  const row = document.createElement("div");
  row.className = "voice-row review-row";
  row.dataset.stem = item.stem;
  const verdict = state.perFileSelections[item.stem];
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
  playBtn.className = "play-btn";
  playBtn.textContent = "▶";
  playBtn.addEventListener("click", () => playAudio(item.source_path));

  const stem = document.createElement("span");
  stem.className = "row-stem";
  stem.textContent = item.stem;
  stem.title = item.stem;

  const text = document.createElement("span");
  text.className = "row-text";
  text.textContent = item.chinese_text || t("step3.no_text");
  text.title = item.chinese_text || "";

  const skipCb = document.createElement("input");
  skipCb.type = "checkbox";
  skipCb.checked = verdict === "skip";
  skipCb.addEventListener("change", () => {
    if (skipCb.checked) state.perFileSelections[item.stem] = "skip";
    else delete state.perFileSelections[item.stem];
    row.classList.toggle("skipped", skipCb.checked);
    updateReviewSummary();
    refreshGroupCounts();  // in-place — no scroll/DOM rebuild
  });

  row.append(playBtn, stem, text, skipCb);
  return row;
}

let currentAudio = null;
function playAudio(sourcePath) {
  if (currentAudio) { currentAudio.pause(); currentAudio = null; }
  const url = `/api/preview?path=${encodeURIComponent(sourcePath)}`;
  currentAudio = new Audio(url);
  currentAudio.play().catch(err => console.warn("playback failed:", err));
}

document.getElementById("review-search").addEventListener("input", renderVoiceList);

document.getElementById("btn-back-to-mods").addEventListener("click", () => {
  showStep("step-mods");
});

// ---------- Preview generated output voices ----------
state.previewItems = [];

document.getElementById("btn-preview-output").addEventListener("click", async () => {
  await saveConfig();
  const cfg = state.config;
  if (!cfg.mo2_path) {
    alert(t("preview.alert_mo2_first"));
    return;
  }
  socket.emit("load_output_voices", { mo2_path: cfg.mo2_path, csv_path: cfg.csv_path || "" });
});

document.getElementById("btn-preview-back").addEventListener("click", () => {
  showStep("step-config");
});

document.getElementById("preview-search").addEventListener("input", renderPreviewList);

socket.on("output_voices", ({ items, output_dir, message }) => {
  state.previewItems = items || [];
  state.lastPreviewSummary = {
    count: state.previewItems.length,
    output_dir,
    message,
  };
  renderPreviewSummary();
  renderPreviewList();
  showStep("step-preview");
});

function renderPreviewSummary() {
  const s = state.lastPreviewSummary;
  if (!s) return;
  const summary = document.getElementById("preview-summary");
  if (s.count === 0) {
    // If the backend sent a custom message string (likely already localized
    // or generic), prefer it; otherwise generate from i18n.
    summary.textContent = s.message || t("preview.summary_empty", { dir: s.output_dir || "" });
  } else {
    summary.textContent = t("preview.summary", { n: s.count, dir: s.output_dir || "" });
  }
}

function filteredPreviewItems() {
  const q = document.getElementById("preview-search").value.toLowerCase();
  if (!q) return state.previewItems;
  return state.previewItems.filter(it =>
    it.stem.toLowerCase().includes(q) ||
    it.voice_type.toLowerCase().includes(q) ||
    it.plugin.toLowerCase().includes(q) ||
    (it.chinese_text || "").toLowerCase().includes(q)
  );
}

// Group items by plugin → voice_type so the preview is browsable.
// Open/closed state is preserved across re-renders via state.openGroups.
state.openGroups = new Set();  // keys "plugin" or "plugin//voice_type"

function groupPreviewItems(items) {
  // Map plugin → Map voice_type → items[]
  const byPlugin = new Map();
  for (const it of items) {
    if (!byPlugin.has(it.plugin)) byPlugin.set(it.plugin, new Map());
    const byVT = byPlugin.get(it.plugin);
    if (!byVT.has(it.voice_type)) byVT.set(it.voice_type, []);
    byVT.get(it.voice_type).push(it);
  }
  return byPlugin;
}

function renderPreviewList() {
  const container = document.getElementById("preview-list");
  container.innerHTML = "";

  const items = filteredPreviewItems();
  const isFiltering = !!document.getElementById("preview-search").value.trim();
  const grouped = groupPreviewItems(items);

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
    const pluginKey = plugin;

    const pluginEl = document.createElement("details");
    pluginEl.className = "group-plugin";
    pluginEl.open = isFiltering || state.openGroups.has(pluginKey);
    pluginEl.addEventListener("toggle", () => {
      if (pluginEl.open) state.openGroups.add(pluginKey);
      else state.openGroups.delete(pluginKey);
    });

    const pluginSummary = document.createElement("summary");
    pluginSummary.innerHTML =
      `<span class="group-name">${escapeHtml(plugin)}</span>` +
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
      vtItems.sort((a, b) => a.stem.localeCompare(b.stem));
      for (const it of vtItems) list.appendChild(buildPreviewRow(it));
      vtEl.appendChild(list);

      pluginEl.appendChild(vtEl);
    }
    container.appendChild(pluginEl);
  }
}

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

// In-place row updates avoid wiping scroll/group state on regen/delete events.
function findPreviewRow(stem) {
  return document.querySelector(`#preview-list .voice-row[data-stem="${CSS.escape(stem)}"]`);
}

function buildPreviewRow(item) {
  const row = document.createElement("div");
  row.className = "voice-row preview-row";
  if (item.has_override) row.classList.add("has-override");
  row.dataset.stem = item.stem;

  const playBtn = document.createElement("button");
  playBtn.className = "play-btn";
  playBtn.textContent = "▶";
  playBtn.addEventListener("click", () => playAudio(item.source_path));

  const stem = document.createElement("span");
  stem.className = "row-stem";
  stem.textContent = item.stem;
  stem.title = item.stem;

  const text = document.createElement("span");
  text.className = "row-text";
  text.textContent = item.chinese_text || t("step3.no_text");
  text.title = item.chinese_text || "";

  const actions = document.createElement("div");
  actions.className = "row-actions";

  const origBtn = document.createElement("button");
  origBtn.textContent = t("preview.btn_play_original");
  origBtn.title = item.original_path
    ? t("preview.btn_play_original_tooltip")
    : t("preview.btn_play_original_disabled_tooltip");
  origBtn.disabled = !item.original_path;
  origBtn.addEventListener("click", () => {
    if (item.original_path) playAudio(item.original_path);
  });

  const editBtn = document.createElement("button");
  editBtn.textContent = "✏";
  editBtn.title = t("preview.btn_edit_tooltip");
  editBtn.disabled = !item.original_path;  // need source for ref audio
  editBtn.addEventListener("click", () => openEditModal(item));

  const delBtn = document.createElement("button");
  delBtn.className = "btn-delete";
  delBtn.textContent = "🗑";
  delBtn.title = t("preview.btn_delete_tooltip");
  delBtn.addEventListener("click", () => confirmDelete(item));

  actions.append(origBtn, editBtn, delBtn);
  row.append(playBtn, stem, text, actions);
  return row;
}

// ---------- Edit / regenerate modal ----------
state.editingItem = null;

function openEditModal(item) {
  state.editingItem = item;
  document.getElementById("edit-modal-meta").textContent =
    `${item.plugin} / ${item.voice_type} / ${item.stem}`;
  document.getElementById("edit-text").value = item.chinese_text || "";
  document.getElementById("edit-modal-status").textContent = "";
  setEditModalBusy(false);
  document.getElementById("edit-modal").classList.remove("hidden");
}

function closeEditModal() {
  state.editingItem = null;
  document.getElementById("edit-modal").classList.add("hidden");
}

function setEditModalBusy(busy) {
  document.getElementById("btn-regen-confirm").disabled = busy;
  document.getElementById("btn-regen-cancel").disabled = busy;
  document.getElementById("edit-text").disabled = busy;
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
  setEditModalBusy(true);
  document.getElementById("edit-modal-status").textContent = t("modal.edit.regenerating");
  socket.emit("regenerate_voice", {
    mo2_path: state.config.mo2_path,
    stem: item.stem,
    voice_type: item.voice_type,
    plugin: item.plugin,
    new_text: newText,
  });
});

socket.on("regen_started", ({ stem }) => {
  // No-op for now — modal already shows a status message.
});

socket.on("regen_complete", ({ stem, new_text, has_override }) => {
  const it = state.previewItems.find(p => p.stem === stem);
  if (it) {
    it.chinese_text = new_text;
    it.has_override = !!has_override;
  }
  // Update the row in-place so we don't lose scroll position or open groups.
  const row = findPreviewRow(stem);
  if (row) {
    row.classList.toggle("has-override", !!has_override);
    const textEl = row.querySelector(".row-text");
    if (textEl) {
      textEl.textContent = new_text || t("step3.no_text");
      textEl.title = new_text || "";
    }
  }
  if (state.editingItem && state.editingItem.stem === stem) {
    document.getElementById("edit-modal-status").textContent = t("modal.edit.done");
    setTimeout(closeEditModal, 600);
  }
});

socket.on("regen_failed", ({ stem, message }) => {
  if (state.editingItem && state.editingItem.stem === stem) {
    setEditModalBusy(false);
    document.getElementById("edit-modal-status").textContent = t("modal.edit.failed", { message });
  } else {
    alert(t("error.regen_failed", { message }));
  }
});

// ---------- Delete ----------
function confirmDelete(item) {
  const ok = confirm(t("modal.delete.confirm", { stem: item.stem }));
  if (!ok) return;
  socket.emit("delete_voice", {
    mo2_path: state.config.mo2_path,
    stem: item.stem,
    voice_type: item.voice_type,
    plugin: item.plugin,
  });
}

socket.on("delete_complete", ({ stem }) => {
  state.previewItems = state.previewItems.filter(p => p.stem !== stem);
  // Remove the single row from the DOM in place.
  const row = findPreviewRow(stem);
  if (row) {
    const vtGroup = row.closest(".group-voicetype");
    const pluginGroup = row.closest(".group-plugin");
    row.remove();
    // Empty voice-type group? Drop it. Same for plugin group.
    if (vtGroup && !vtGroup.querySelector(".voice-row")) vtGroup.remove();
    if (pluginGroup && !pluginGroup.querySelector(".voice-row")) pluginGroup.remove();
  }
  // After a delete, refresh the preview summary using the cached payload but
  // with the new count.
  if (state.lastPreviewSummary) {
    state.lastPreviewSummary = {
      ...state.lastPreviewSummary,
      count: state.previewItems.length,
    };
  }
  // Without a known output_dir we just show the short variant.
  document.getElementById("preview-summary").textContent =
    t("preview.summary_short", { n: state.previewItems.length });
});

socket.on("delete_failed", ({ stem, message }) => {
  alert(t("error.delete_failed", { stem, message }));
});

document.getElementById("btn-start-process").addEventListener("click", () => {
  state.processing = true;
  socket.emit("start_process", {
    mo2_path: state.config.mo2_path,
    csv_path: state.config.csv_path,
    selected_mod_names: Array.from(state.selectedLoose),
    selected_vanilla_bsas: Array.from(state.selectedVanilla),
    selected_bsa_mod_names: Array.from(state.selectedBsa),
    per_file_selections: state.perFileSelections,
  });
  showStep("step-process");
});

// ---------- Step 4: Processing ----------
function renderPhase(phase_name) {
  const key = `phase.${phase_name}`;
  // Fallback to the raw phase name when no translation exists (e.g. a backend
  // adds a new phase we don't yet know about).
  const dictHas = (I18N[CURRENT_LANG] && I18N[CURRENT_LANG][key]) ||
                  (I18N.zh && I18N.zh[key]);
  document.getElementById("phase-indicator").textContent =
    dictHas ? t(key) : phase_name;
}

socket.on("phase_change", ({ phase_name }) => {
  state.lastPhase = phase_name;
  renderPhase(phase_name);
});

function renderProgress(p) {
  document.getElementById("progress-bar").value = p.percent;
  let meta = t("step4.progress_meta", {
    current: p.current,
    total: p.total,
    percent: p.percent.toFixed(1),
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
  renderProgress(p);
  const log = document.getElementById("process-log");
  const line = document.createElement("div");
  // Log lines are deliberately untranslated — they're a debug stream of paths.
  line.textContent = `[${p.phase}] ${p.plugin}/${p.voice_type}/${p.file_name}`;
  log.appendChild(line);
  while (log.children.length > 500) log.removeChild(log.firstChild);
  log.scrollTop = log.scrollHeight;
});

socket.on("paused", ({ completed, total }) => {
  state.processing = false;
  alert(t("step4.paused_alert", { completed, total }));
  showStep("step-config");
});

socket.on("cancelled", () => {
  state.processing = false;
  alert(t("step4.cancelled_alert"));
  showStep("step-config");
});

document.getElementById("btn-pause").addEventListener("click", () => {
  if (confirm(t("step4.confirm_pause"))) socket.emit("pause");
});

document.getElementById("btn-cancel").addEventListener("click", () => {
  if (confirm(t("step4.confirm_cancel"))) socket.emit("cancel");
});

// ---------- Step 5: Complete ----------
function renderComplete(payload) {
  const { generated, skipped_error, skipped_existing, recovered, output_dir } = payload;
  let html = `<p>${t("step5.summary", { generated, skippedError: skipped_error })}</p>`;
  // Explain a small "generated" number before the user reads it as files
  // going missing.
  if (skipped_existing) {
    html += `<p>${t("step5.skipped_existing", { n: skipped_existing })}</p>`;
  }
  if (recovered) {
    html += `<p>${t("step5.recovered", { n: recovered })}</p>`;
  }
  html += `<p>${t("step5.output", { outputDir: escapeHtml(output_dir || "") })}</p>`;
  document.getElementById("complete-summary").innerHTML = html;
}

// Emitted once the backend knows how much of the work list is already done.
// Without this the user sees the total drop between runs with no explanation.
socket.on("work_planned", ({ total, todo, skipped_existing, engine }) => {
  state.workPlanned = { total, todo, skipped_existing, engine };
  const log = document.getElementById("process-log");
  const line = document.createElement("div");
  line.textContent = t("step4.plan_line", {
    engine, todo, total, skipped: skipped_existing,
  });
  log.appendChild(line);
});

socket.on("complete", (payload) => {
  state.processing = false;
  state.lastComplete = payload;
  renderComplete(payload);
  showStep("step-complete");
});

// ---------- Errors ----------
socket.on("error", ({ message, recoverable }) => {
  state.processing = false;
  alert(t("error.generic", { message }));
  if (!recoverable) showStep("step-config");
});

// ---------- Resume prompt ----------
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
  socket.emit("cancel");
  document.getElementById("resume-modal").classList.add("hidden");
});

// loadConfig() already calls checkResumeOnMo2PathReady() at the end
