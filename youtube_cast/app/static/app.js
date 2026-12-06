// YouTube Cast UI. All URLs are relative so it works behind HA ingress.
const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (s) => {
  s = Math.max(0, Math.floor(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${x}` : `${m}:${x}`;
};

async function api(path, { method = "GET", body } = {}) {
  const r = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const err = new Error(data.error || `${r.status} ${r.statusText}`);
    err.needsAccount = data.needs_account;
    throw err;
  }
  return data;
}

let toastTimer;
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 3500);
}

// ---------------------------------------------------------------- browsing
const view = { kind: "feed", name: "home", query: "", continuation: null, loading: false, title: "" };
let player = null;
let cfg = null;

function cardHTML(item, i) {
  const badge = item.is_live ? `<span class="badge live">LIVE</span>`
    : item.duration ? `<span class="badge">${esc(item.duration)}</span>` : "";
  const chan = item.channel_id
    ? `<a href="#" data-channel="${esc(item.channel_id)}">${esc(item.channel)}</a>` : esc(item.channel);
  const playing = player?.current?.id === item.id ? " playing" : "";
  return `<div class="card${playing}" data-i="${i}">
    <div class="thumb"><img loading="lazy" src="${esc(item.thumb)}" alt="">${badge}</div>
    <div class="title">${esc(item.title)}</div>
    <div class="sub">${chan}${item.meta ? ` · ${esc(item.meta)}` : ""}</div></div>`;
}

let items = [];
const gridHTML = (list, start) => list.map((it, k) => cardHTML(it, start + k)).join("");

function shelfHTML(b, start) {
  return `<section class="shelf${b.hidden ? " collapsed" : ""}" data-title="${esc(b.title)}">
    <div class="shelf-head">
      <svg class="chev" viewBox="0 0 24 24"><path d="M7 10l5 5 5-5z"/></svg>
      <h3>${esc(b.title)}</h3><span class="count">${b.items.length} videos${b.hidden ? " · hidden" : ""}</span>
      <span class="spacer"></span>
      <button class="link" data-hide-section="${esc(b.title)}">${b.hidden ? "Unhide" : "Hide category"}</button>
    </div>
    <div class="grid">${gridHTML(b.items, start)}</div></section>`;
}

// Feeds come as blocks: plain grids and titled YouTube shelves (categories).
function render(append, newItems, blocks) {
  const root = $("#grid");
  if (!append) { items = []; root.innerHTML = ""; }
  for (const b of blocks || [{ type: "grid", items: newItems }]) {
    const start = items.length;
    items = items.concat(b.items);
    if (b.type === "shelf") {
      root.insertAdjacentHTML("beforeend", shelfHTML(b, start));
      continue;
    }
    let g = root.lastElementChild;
    if (!g || !g.classList.contains("grid")) {
      g = document.createElement("div");
      g.className = "grid";
      root.appendChild(g);
    }
    g.insertAdjacentHTML("beforeend", gridHTML(b.items, start));
  }
}

function skeleton(n = 12) {
  $("#grid").innerHTML = `<div class="grid">${Array.from({ length: n },
    () => `<div class="card skeleton"><div class="thumb"></div><div class="title"></div><div class="sub"></div></div>`).join("")}</div>`;
}

function notice(html) {
  const n = $("#notice");
  n.hidden = !html;
  n.innerHTML = html || "";
}

function pathFor(v, cont) {
  const c = cont ? `continuation=${encodeURIComponent(cont)}` : "";
  if (v.kind === "feed") return `api/feed/${v.name}${c ? "?" + c : ""}`;
  if (v.kind === "search") return `api/search?q=${encodeURIComponent(v.query)}${c ? "&" + c : ""}`;
  if (v.kind === "channel") return `api/channel/${v.name}${c ? "?" + c : ""}`;
  if (v.kind === "related") return `api/related/${v.name}`;
}

async function load(append = false) {
  if (view.loading || (append && !view.continuation)) return;
  view.loading = true;
  const token = Symbol();
  load.token = token;
  if (!append) { notice(""); skeleton(); }
  try {
    const page = await api(pathFor(view, append ? view.continuation : null));
    if (load.token !== token) return;
    view.continuation = page.continuation;
    if (!append) $("#grid").innerHTML = "";
    render(append, page.items, page.blocks);
    const t = $("#pageTitle");
    t.hidden = !(view.title || page.title);
    t.textContent = page.title || view.title;
    if (!append && !page.items.length) {
      const fix = page.signed_out ? `<br><button class="primary" onclick="openSettings()">Open settings</button>` : "";
      const tip = view.kind === "feed" && view.name === "home" && !page.signed_out
        ? `<br><br>YouTube only builds a Home feed when watch history is on for your main account
           (myactivity.google.com → YouTube History). Subscriptions, Watch later and Search work either way.` : "";
      notice(page.message ? `<b>YouTube says:</b> ${esc(page.message)}${tip}${fix}` : "Nothing here.");
    }
    if (page.link && page.items[0]) openSheet(0);
  } catch (e) {
    if (load.token !== token) return;
    $("#grid").innerHTML = "";
    notice(e.needsAccount
      ? `${esc(e.message)}<br><button class="primary" onclick="openSettings()">Open settings</button>`
      : `Couldn't load: ${esc(e.message)}`);
  } finally {
    view.loading = false;
  }
}

function go(kind, name, extra = {}) {
  Object.assign(view, { kind, name, continuation: null, title: "", query: "" }, extra);
  $$("#tabs button").forEach((b) => b.classList.toggle("on", kind === "feed" && b.dataset.tab === name));
  window.scrollTo(0, 0);
  load();
}

new IntersectionObserver((e) => { if (e[0].isIntersecting) load(true); }, { rootMargin: "800px" })
  .observe($("#sentinel"));

$("#tabs").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (b) { $("#q").value = ""; go("feed", b.dataset.tab); }
});

$("#searchForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = $("#q").value.trim();
  if (q) go("search", null, { query: q, title: "" });
  $("#q").blur();
});

$("#grid").addEventListener("click", (e) => {
  const ch = e.target.closest("[data-channel]");
  if (ch) {
    e.preventDefault(); e.stopPropagation();
    go("channel", ch.dataset.channel, { title: ch.textContent });
    return;
  }
  const hide = e.target.closest("[data-hide-section]");
  if (hide) { toggleSection(hide.dataset.hideSection); return; }
  const head = e.target.closest(".shelf-head");
  if (head) { head.parentElement.classList.toggle("collapsed"); return; }
  const card = e.target.closest(".card[data-i]");
  if (card) openSheet(+card.dataset.i);
});

async function toggleSection(title) {
  cfg = cfg || await api("api/settings");
  const key = title.toLowerCase();
  const hidden = new Set(cfg.settings.hidden_sections);
  const nowHidden = !hidden.has(key);
  if (nowHidden) hidden.add(key); else hidden.delete(key);
  try {
    cfg = await api("api/settings", { method: "POST", body: { hidden_sections: [...hidden] } });
  } catch (err) { toast(err.message); return; }
  $$(".shelf").filter((el) => el.dataset.title.toLowerCase() === key).forEach((el) => {
    el.classList.toggle("collapsed", nowHidden);
    el.querySelector("[data-hide-section]").textContent = nowHidden ? "Unhide" : "Hide category";
    const c = el.querySelector(".count");
    c.textContent = c.textContent.replace(" · hidden", "") + (nowHidden ? " · hidden" : "");
  });
  toast(nowHidden ? `Hid “${title}”. It stays collapsed from now on.` : `“${title}” is back`);
}

// ---------------------------------------------------------------- action sheet
let sheetItem = null;
function openSheet(i) {
  sheetItem = items[i];
  $("#sheetThumb").src = sheetItem.thumb.replace("mqdefault", "hqdefault");
  $("#sheetTitle").textContent = sheetItem.title;
  $("#sheetChannel").textContent = sheetItem.channel;
  $("#sheetChannel").hidden = !sheetItem.channel_id;
  $("#sheetHideChannel").hidden = !sheetItem.channel_id;
  $("#sheet").hidden = false;
}
$$("[data-play]").forEach((b) => b.addEventListener("click", async () => {
  const item = sheetItem;
  $("#sheet").hidden = true;
  if (!player?.device?.uuid) { toast("Pick your TV first"); openSettings(); return; }
  if (b.dataset.play === "now") toast(`Starting “${item.title}” on the TV…`);
  try {
    player = await api("api/play", { method: "POST", body: { item, mode: b.dataset.play } });
    renderPlayer();
  } catch (e) { toast(e.message); }
}));
$("#sheetChannel").addEventListener("click", () => {
  $("#sheet").hidden = true;
  go("channel", sheetItem.channel_id, { title: sheetItem.channel });
});
$("#sheetHideChannel").addEventListener("click", async () => {
  const it = sheetItem;
  $("#sheet").hidden = true;
  cfg = cfg || await api("api/settings");
  const list = cfg.settings.hidden_channels.filter((c) => c.id !== it.channel_id);
  list.push({ id: it.channel_id, name: it.channel });
  try {
    cfg = await api("api/settings", { method: "POST", body: { hidden_channels: list } });
    toast(`You won't see ${it.channel} in your feeds. Undo in Settings → Hidden.`);
    load();
  } catch (err) { toast(err.message); }
});
$("#sheetRelated").addEventListener("click", () => {
  $("#sheet").hidden = true;
  go("related", sheetItem.id, { title: `More like “${sheetItem.title}”` });
});

// ---------------------------------------------------------------- player
async function control(action, value) {
  try {
    player = await api("api/control", { method: "POST", body: { action, value } });
    renderPlayer();
  } catch (e) { toast(e.message); }
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-act]");
  if (b) control(b.dataset.act);
  const c = e.target.closest("[data-close]");
  if (c) $("#" + c.dataset.close).hidden = true;
});
$$(".modal").forEach((m) => m.addEventListener("click", (e) => { if (e.target === m && m.id !== "signin") m.hidden = true; }));
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") $$(".modal, .drawer").forEach((m) => { if (m.id !== "signin") m.hidden = true; });
  if (e.key === " " && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName) && player?.current) {
    e.preventDefault(); control("toggle");
  }
});

let seeking = false;
const seek = $("#seek");
seek.addEventListener("input", () => {
  seeking = true;
  seek.style.setProperty("--p", `${(seek.value / (seek.max || 1)) * 100}%`);
  $("#time").textContent = `${fmt(seek.value)} / ${fmt(player?.duration)}`;
});
seek.addEventListener("change", async () => { await control("seek", +seek.value); seeking = false; });

let volTimer;
$("#vol").addEventListener("input", (e) => {
  clearTimeout(volTimer);
  volTimer = setTimeout(() => control("volume", e.target.value / 100), 150);
});
const QUALITIES = [["2160", "4K"], ["1440", "1440p"], ["1080", "1080p"], ["720", "720p"], ["480", "480p"]];
function renderQualityMenu() {
  const p = player, st = p?.stream;
  const now = st?.height
    ? `Now: ${st.height}p${st.fps ? " " + Math.round(st.fps) + "fps" : ""} ${st.codec}${st.kbps ? ` · ${(st.kbps / 1000).toFixed(1)} Mbps` : ""}` : "";
  $("#qualityMenu").innerHTML = `<div class="mh">Max quality</div>` +
    QUALITIES.map(([v, l]) => `<button class="mi${p?.quality === v ? " on" : ""}" data-quality="${v}">${l}${p?.quality === v ? "<span>✓</span>" : ""}</button>`).join("") +
    (now ? `<div class="mh">${esc(now)}</div>` : "") +
    (p?.download_mbps ? `<div class="mh">Downloading from YouTube at ${p.download_mbps} Mbps</div>` : "");
}
$("#qualityBtn").addEventListener("click", (e) => {
  e.stopPropagation();
  const m = $("#qualityMenu");
  m.hidden = !m.hidden;
  if (!m.hidden) renderQualityMenu();
});
$("#qualityMenu").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-quality]");
  if (!b) return;
  $("#qualityMenu").hidden = true;
  toast(`Switching to ${b.textContent.replace("✓", "")}…`);
  await control("quality", b.dataset.quality);
});
document.addEventListener("click", (e) => {
  if (!e.target.closest(".qwrap")) $("#qualityMenu").hidden = true;
});
$("#autoplayBtn").addEventListener("click", () => control("autoplay", !player?.autoplay));
$("#queueBtn").addEventListener("click", () => { $("#queue").hidden = !$("#queue").hidden; renderQueue(); });

function renderPlayer() {
  const p = player;
  if (!p) return;
  $("#tvName").textContent = p.device.name || "No TV";
  $("#tvDot").classList.toggle("on", p.device.connected);
  if (p.toast && p.toast !== renderPlayer.lastToast) toast(p.toast);
  renderPlayer.lastToast = p.toast;

  const cur = p.current;
  $("#bar").hidden = !cur;
  document.documentElement.style.setProperty("--bar-h", cur ? "92px" : "0px");
  if (!cur) return;

  $("#npThumb").src = cur.thumb;
  $("#npTitle").textContent = cur.title || "Loading…";
  const state = { loading: "Starting on the TV…", buffering: "Buffering…", paused: "Paused",
    idle: "Stopped", countdown: "Up next…" }[p.status];
  $("#npSub").textContent = (state ? `${state} · ` : "") + (cur.channel || "");
  const st = p.stream;
  $("#qualityBtn").textContent = st?.height ? `${st.height}p${st.fps > 30 ? Math.round(st.fps) : ""} ${st.codec}` : `${p.quality}p`;
  $("#qualityBtn").title = st?.kbps ? `${(st.kbps / 1000).toFixed(1)} Mbps` : "Video quality";
  if (!$("#qualityMenu").hidden) renderQualityMenu();
  renderAccountBadge(st);
  $("#playIcon").setAttribute("d", p.status === "playing" || p.status === "buffering"
    ? "M6 5h4v14H6zm8 0h4v14h-4z" : "M8 5v14l11-7z");

  const dur = p.duration || cur.seconds || 0;
  seek.disabled = p.live || !dur;
  if (!seeking) {
    seek.max = Math.max(1, Math.floor(dur));
    seek.value = Math.floor(p.position);
    seek.style.setProperty("--p", `${dur ? (p.position / dur) * 100 : 0}%`);
    $("#time").textContent = p.live ? "LIVE" : `${fmt(p.position)} / ${fmt(dur)}`;
  }
  $("#sbMarks").innerHTML = dur ? p.segments.map((s) =>
    `<i style="left:${(s.start / dur) * 100}%;width:${((s.end - s.start) / dur) * 100}%"></i>`).join("") : "";
  if (p.volume != null && document.activeElement !== $("#vol")) $("#vol").value = Math.round(p.volume * 100);
  $("#autoplayBtn").classList.toggle("on", p.autoplay);

  const cd = $("#countdown");
  cd.hidden = !p.countdown;
  if (p.countdown) $("#countdownText").textContent =
    `Up next in ${p.countdown.seconds}s: ${p.countdown.item?.title || ""}`;

  $$(".card").forEach((c) => c.classList.toggle("playing", items[+c.dataset.i]?.id === cur.id));
  if (!$("#queue").hidden) renderQueue();
}

function renderQueue() {
  const p = player;
  if (!p) return;
  const sig = JSON.stringify([p.index, p.queue.map((q) => q.id + q.title), p.up_next?.id]);
  if (sig === renderQueue.sig) return;
  renderQueue.sig = sig;
  $("#queueList").innerHTML = p.queue.map((q, i) => `
    <li class="qi${i === p.index ? " cur" : i < p.index ? " past" : ""}" data-jump="${i}">
      <img src="${esc(q.thumb)}" alt="">
      <div class="t"><b>${esc(q.title || "Loading…")}</b><span>${esc(q.channel)}</span></div>
      ${i !== p.index ? `<button class="icon" data-remove="${i}" title="Remove">✕</button>` : ""}
    </li>`).join("") || `<p class="hint">Nothing queued.</p>`;
  const un = p.index + 1 >= p.queue.length && p.up_next;
  $("#upNextBox").innerHTML = un ? `<div class="upnext-label">Autoplay next</div>
    <div class="qi"><img src="${esc(un.thumb)}" alt=""><div class="t"><b>${esc(un.title)}</b><span>${esc(un.channel)}</span></div></div>` : "";
}
$("#queueList").addEventListener("click", (e) => {
  const rm = e.target.closest("[data-remove]");
  if (rm) { e.stopPropagation(); control("remove", +rm.dataset.remove); return; }
  const j = e.target.closest("[data-jump]");
  if (j) control("jump", +j.dataset.jump);
});

async function poll() {
  try {
    player = await api("api/state");
    renderPlayer();
  } catch { /* add-on restarting */ }
  setTimeout(poll, document.hidden ? 5000 : 1000);
}

// ---------------------------------------------------------------- settings
async function openSettings() {
  if (cfg && cfg.can_edit === false) {
    toast("Only the admins chosen in the add-on's configuration can change settings.");
    return;
  }
  $("#settings").hidden = false;
  await Promise.all([loadSettings(), loadDevices()]);
}
window.openSettings = openSettings;
$("#settingsBtn").addEventListener("click", openSettings);
$("#tvChip").addEventListener("click", openSettings);

const ACCOUNT_TEXT = {
  browse: { title: "Main account", desc: "Shows your recommendations, subscriptions and Watch later. Only used to read lists, never to play." },
  playback: { title: "Playback account", desc: "Optional spare account, used to play videos when YouTube insists on a sign-in (age-restricted videos). Don't use your main account here." },
};

function ago(ts) {
  const m = Math.round((Date.now() / 1000 - ts) / 60);
  return m < 2 ? "just now" : m < 90 ? `${m} min ago` : m < 48 * 60 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} days ago`;
}
function accountStatus(a) {
  const how = a.method === "browser" ? "Signed in with Google, kept fresh automatically" : "Imported cookies";
  if (a.status === "expired")
    return `<span class="acct-status bad">Sign-in expired. Click Sign in again.</span>`;
  return `<span class="acct-status ok">✓ Working</span> · ${how}${a.checked ? ` · checked ${ago(a.checked)}` : ""}`;
}

function renderAccounts(accounts) {
  for (const slot of ["browse", "playback"]) {
    const a = accounts[slot], t = ACCOUNT_TEXT[slot];
    $(`#acct-${slot}`).innerHTML = `
      ${a.signed_in && a.photo ? `<img src="${esc(a.photo)}" alt="">` : `<div class="avatar-empty">${slot === "browse" ? "★" : "▶"}</div>`}
      <div class="who"><b>${t.title}</b>${a.signed_in ? ` · ${esc(a.name)} <small>${esc(a.handle || "")}</small>` : ""}
        <small>${a.signed_in ? accountStatus(a) : t.desc}</small></div>
      ${a.signed_in
        ? `<button data-signin="${slot}" class="${a.status === "expired" ? "primary" : ""}">${a.status === "expired" ? "Sign in again" : "Change"}</button><button class="link" data-signout="${slot}">Remove</button>`
        : `<button class="primary" data-signin="${slot}">Sign in</button>`}`;
  }
}

async function loadSettings() {
  cfg = await api("api/settings");
  const s = cfg.settings;
  for (const key of ["quality", "countdown", "playback_account_mode", "stream_host"]) $(`#s-${key}`).value = s[key] ?? "";
  for (const key of ["autoplay", "hide_shorts", "personalize_up_next"]) $(`#s-${key}`).checked = !!s[key];
  $("#sbCats").innerHTML = cfg.sponsor_categories.map((c) =>
    `<label><input type="checkbox" value="${c}" ${s.sponsorblock.includes(c) ? "checked" : ""}>${c.replace("_", " ")}</label>`).join("");
  renderAccounts(cfg.accounts);
  renderHidden();
}

function renderHidden() {
  const st = cfg.settings;
  const tags = [
    ...st.hidden_sections.map((t) => `<span class="tag">Category: ${esc(t)}<button class="icon" data-unhide-section="${esc(t)}" title="Unhide">✕</button></span>`),
    ...st.hidden_channels.map((c) => `<span class="tag">Channel: ${esc(c.name || c.id)}<button class="icon" data-unhide-channel="${esc(c.id)}" title="Unhide">✕</button></span>`),
  ];
  $("#hiddenList").innerHTML = tags.join("") || `<p class="hint">Nothing hidden.</p>`;
}
$("#hiddenList").addEventListener("click", async (e) => {
  const sec = e.target.closest("[data-unhide-section]");
  const ch = e.target.closest("[data-unhide-channel]");
  const st = cfg.settings;
  const body = sec ? { hidden_sections: st.hidden_sections.filter((t) => t !== sec.dataset.unhideSection) }
    : ch ? { hidden_channels: st.hidden_channels.filter((c) => c.id !== ch.dataset.unhideChannel) } : null;
  if (!body) return;
  cfg = await api("api/settings", { method: "POST", body });
  renderHidden();
  load();
});

async function saveSetting(change) {
  try {
    cfg = await api("api/settings", { method: "POST", body: change });
    toast("Saved");
    if ("hide_shorts" in change) load();
  } catch (e) { toast(e.message); }
}
$("#s-quality").addEventListener("change", (e) => saveSetting({ quality: e.target.value }));
$("#s-countdown").addEventListener("change", (e) => saveSetting({ countdown: +e.target.value }));
$("#s-playback_account_mode").addEventListener("change", (e) => saveSetting({ playback_account_mode: e.target.value }));
$("#s-stream_host").addEventListener("change", (e) => saveSetting({ stream_host: e.target.value.trim() }));
for (const key of ["autoplay", "hide_shorts", "personalize_up_next"])
  $(`#s-${key}`).addEventListener("change", (e) => saveSetting({ [key]: e.target.checked }));
$("#sbCats").addEventListener("change", () =>
  saveSetting({ sponsorblock: $$("#sbCats input:checked").map((i) => i.value) }));

async function loadDevices() {
  const list = $("#deviceList");
  list.innerHTML = `<p class="hint">Looking for TVs…</p>`;
  try {
    let d = await api("api/devices");
    if (!d.devices.length) { await new Promise((r) => setTimeout(r, 2500)); d = await api("api/devices"); }
    list.innerHTML = d.devices.map((dev) => `
      <button class="device${dev.uuid === d.selected ? " sel" : ""}" data-uuid="${dev.uuid}">
        <span class="n">${esc(dev.name)}<small>${esc([dev.manufacturer, dev.model].filter(Boolean).join(" "))}${dev.type === "group" ? " · speaker group" : ""}</small></span>
        ${dev.uuid === d.selected ? `<span>${d.connected ? "✓ Connected" : "Selected"}</span>` : ""}
      </button>`).join("") || `<p class="hint">No Cast devices found. Make sure the TV is on and on the same network.</p>`;
    renderDevicePrefs(d.devices.find((x) => x.uuid === d.selected));
  } catch (e) { list.innerHTML = `<p class="hint">${esc(e.message)}</p>`; }
}
$("#refreshDevices").addEventListener("click", loadDevices);

let prefsUuid = null;
function renderDevicePrefs(dev) {
  $("#devicePrefs").hidden = !dev;
  if (!dev) return;
  prefsUuid = dev.uuid;
  $("#devicePrefsTitle").textContent = `${dev.name}: playback`;
  $("#d-codec").value = dev.prefs.codec;
  setDelay(dev.prefs.audio_delay_ms, false);
}
async function savePrefs(change) {
  try {
    await api("api/devices/prefs", { method: "POST", body: { uuid: prefsUuid, ...change } });
    toast("Saved for this TV");
  } catch (e) { toast(e.message); }
}
let delayTimer;
function setDelay(ms, save = true) {
  ms = Math.max(-1000, Math.min(1000, Math.round(ms / 10) * 10));
  $("#d-delay").value = ms;
  $("#d-delay-out").textContent = ms === 0 ? "In sync" : `${ms > 0 ? "+" : ""}${ms} ms`;
  if (save) {
    clearTimeout(delayTimer);
    delayTimer = setTimeout(() => savePrefs({ audio_delay_ms: ms }), 600);
  }
}
$("#d-codec").addEventListener("change", (e) => savePrefs({ codec: e.target.value }));
$("#d-delay").addEventListener("input", (e) => setDelay(+e.target.value));
$("#d-delay-reset").addEventListener("click", () => setDelay(0));
$$("[data-delay]").forEach((b) => b.addEventListener("click", () =>
  setDelay(+$("#d-delay").value + +b.dataset.delay)));
$("#deviceList").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-uuid]");
  if (!b) return;
  b.querySelector(".n").insertAdjacentHTML("beforeend", "<small>Connecting…</small>");
  try {
    await api("api/devices/select", { method: "POST", body: { uuid: b.dataset.uuid } });
    toast("TV saved");
  } catch (err) { toast(err.message); }
  loadDevices();
});

// sign-in wizard
let signinSlot = null;
document.addEventListener("click", async (e) => {
  const si = e.target.closest("[data-signin]");
  if (si) {
    signinSlot = si.dataset.signin;
    $("#signinTitle").textContent = `Sign in: ${ACCOUNT_TEXT[signinSlot].title}`;
    $("#signinWhich").textContent = signinSlot === "browse" ? "your main account" : "your spare playback account";
    $("#cookieText").value = "";
    $("#signinMsg").textContent = "";
    showSigninStep("choose");
    $("#browserStart").hidden = cfg && cfg.browser_signin === false;
    $("#signin").hidden = false;
  }
  const so = e.target.closest("[data-signout]");
  if (so && confirm(`Remove the ${ACCOUNT_TEXT[so.dataset.signout].title.toLowerCase()}?`)) {
    const r = await api(`api/accounts/${so.dataset.signout}`, { method: "DELETE" });
    renderAccounts(r.accounts);
  }
});
$("#cookieFile").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  if (f) $("#cookieText").value = await f.text();
  e.target.value = "";
});
$("#signinSave").addEventListener("click", async () => {
  const msg = $("#signinMsg");
  msg.className = "msg"; msg.textContent = "Checking with YouTube…";
  try {
    const r = await api(`api/accounts/${signinSlot}`, { method: "POST", body: { cookies: $("#cookieText").value } });
    renderAccounts(r.accounts);
    const a = r.accounts[signinSlot];
    msg.className = "msg ok";
    msg.textContent = `Signed in as ${a.name}${a.handle ? ` (${a.handle})` : ""}.`;
    if (r.warning) { msg.className = "msg err"; msg.textContent += " " + r.warning; }
    $("#cookieText").value = "";
    if (signinSlot === "browse") load();
    if (!r.warning) setTimeout(() => ($("#signin").hidden = true), 1400);
  } catch (e) {
    msg.className = "msg err"; msg.textContent = e.message;
  }
});

// ---------------------------------------------------------------- start
(async function init() {
  poll();
  try {
    cfg = await api("api/settings");
    $("#settingsBtn").hidden = cfg.can_edit === false;
    if (!cfg.settings.device_uuid) openSettings();  // first run
    if (!cfg.accounts.browse.signed_in) {
      Object.assign(view, { kind: "search", query: "", continuation: null });
      $$("#tabs button").forEach((b) => b.classList.remove("on"));
      notice(`Sign in your main account in Settings to see your recommendations, or search above.
        <br><button class="primary" onclick="openSettings()">Open settings</button>`);
      return;
    }
  } catch { /* fall through */ }
  go("feed", "home");
})();


// ---------------------------------------------------------------- playback account badge
function renderAccountBadge(st) {
  const b = $("#acctBadge");
  b.hidden = !st;
  if (!st) return;
  const pb = cfg?.accounts?.playback || {};
  b.classList.toggle("used", !!st.used_account);
  b.innerHTML = st.used_account
    ? (pb.photo ? `<img src="${esc(pb.photo)}" alt="">` : "▶")
    : `<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor"><path d="M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8zm0 2c-3 0-8 1.5-8 4v2h16v-2c0-2.5-5-4-8-4z" opacity=".55"/></svg>`;
  b.title = st.account_note || (st.used_account ? "Played with the playback account" : "Played without an account");
}
$("#acctBadge").addEventListener("click", () => toast($("#acctBadge").title));

// ---------------------------------------------------------------- built-in sign-in browser
function showSigninStep(step) {
  $("#signinChoose").hidden = step !== "choose";
  $("#signinBrowser").hidden = step !== "browser";
  $("#signinPanel").classList.toggle("wide-panel", step === "browser");
  if (step !== "browser") $("#vncFrame").src = "about:blank";
}
function vncUrl() {
  const base = location.pathname.replace(/[^/]*$/, "").replace(/^\//, "");
  const q = new URLSearchParams({ path: base + "vnc/ws", autoconnect: "1", scale: "true", resize: "scale", reconnect: "1" });
  return `novnc/vnc_lite.html?${q}`;
}
$("#browserStart").addEventListener("click", async () => {
  const msg = $("#signinMsg");
  msg.className = "msg"; msg.textContent = "Opening the sign-in window…";
  try {
    await api(`api/signin/${signinSlot}/start`, { method: "POST" });
    showSigninStep("browser");
    $("#vncFrame").src = vncUrl();
    msg.textContent = "";
  } catch (e) { msg.className = "msg err"; msg.textContent = e.message; }
});
$("#browserDone").addEventListener("click", async () => {
  const msg = $("#signinMsg");
  msg.className = "msg"; msg.textContent = "Saving your sign-in…";
  $("#browserDone").disabled = true;
  try {
    const r = await api(`api/signin/${signinSlot}/finish`, { method: "POST" });
    renderAccounts(r.accounts);
    if (cfg) cfg.accounts = r.accounts;
    showSigninStep("choose");
    const a = r.accounts[signinSlot];
    msg.className = r.warning ? "msg err" : "msg ok";
    msg.textContent = `Signed in as ${a.name}${a.handle ? ` (${a.handle})` : ""}.` + (r.warning ? " " + r.warning : "");
    if (signinSlot === "browse") load();
    if (!r.warning) setTimeout(() => ($("#signin").hidden = true), 1600);
  } catch (e) {
    msg.className = "msg err"; msg.textContent = e.message;
    showSigninStep("choose");
  } finally { $("#browserDone").disabled = false; }
});
async function cancelBrowser() {
  showSigninStep("choose");
  try { await api("api/signin/cancel", { method: "POST" }); } catch { /* already closed */ }
}
$("#browserCancel").addEventListener("click", cancelBrowser);
$("#signinClose").addEventListener("click", () => { $("#signin").hidden = true; cancelBrowser(); });

// ---- Check playback (diagnostics) ----
$("#diagBtn").addEventListener("click", async () => {
  const btn = $("#diagBtn"), out = $("#diagOut");
  btn.disabled = true; btn.textContent = "Checking…";
  out.innerHTML = "";
  try {
    const d = await api("api/diagnostics");
    const want = parseInt(d.quality || "1080", 10);
    const row = (k, v, cls = "") => `<tr><td>${esc(k)}</td><td class="${cls}">${v}</td></tr>`;
    let html = "<table>";
    html += row("yt-dlp", esc(d.yt_dlp));
    html += row("JS challenge solver", esc(d.yt_dlp_ejs), /missing/.test(d.yt_dlp_ejs) ? "bad" : "");
    html += row("Node.js", esc(d.node), /not available/.test(d.node) ? "bad" : "");
    html += row("PO tokens", esc(d.po_tokens), /running/.test(d.po_tokens) ? "good" : "bad");
    html += row("Download speed", d.download_mbps ? `${d.download_mbps} Mbit/s (last video)` : "play a video first");
    html += row("Selected quality", `${want}p`);
    html += "</table>";
    let advice = [];
    for (const r of d.extraction || []) {
      const best = Object.entries(r.best || {}).sort((a, b) => b[1] - a[1]);
      const top = best.length ? best[0][1] : 0;
      const list = best.map(([c, h]) => `${esc(c)} ${h}p`).join(" · ") || "nothing";
      html += `<p><b>${esc(r.mode)}</b> <span class="hint small">(${r.seconds}s, test video up to 2160p)</span><br>`;
      html += r.error ? `<span class="bad">Failed: ${esc(r.error)}</span>` :
        `<span class="${top >= Math.min(want, 2160) ? "good" : "bad"}">${list}</span>`;
      html += "</p>";
      const warns = (r.warnings || []).filter((w, i, a) => a.indexOf(w) === i);
      if (warns.length) html += `<ul>${warns.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`;
      if (warns.some((w) => /challenge|signature|nsig|n function/i.test(w)))
        advice.push("YouTube's JS challenge couldn't be solved, which hides the high resolutions. Turn on “Update yt-dlp on start” in the add-on's Configuration tab and restart the add-on.");
      if (warns.some((w) => /po.?token|bgutil/i.test(w)))
        advice.push("PO tokens failed. Restart the add-on; if it keeps happening, check the add-on log.");
    }
    if (advice.length) html += `<p class="bad">${[...new Set(advice)].map(esc).join("<br>")}</p>`;
    out.innerHTML = html;
  } catch (e) {
    out.innerHTML = `<p class="bad">Check failed: ${esc(e.message)}</p>`;
  } finally {
    btn.disabled = false; btn.textContent = "Run check";
  }
});
