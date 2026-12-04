"use strict";
// 所有后端返回的文字一律用 textContent / createTextNode 写入页面，不使用 innerHTML。

const $ = (sel, root = document) => root.querySelector(sel);
const KEY = "pa_token";
let toastTimer = null;

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 3500);
}

class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

async function api(path, opts = {}) {
  const headers = { "Authorization": "Bearer " + (localStorage.getItem(KEY) || "") };
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  const resp = await fetch("/api" + path, {
    method: opts.method || "GET",
    headers,
    body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
  });
  let data = null;
  try { data = await resp.json(); } catch (_) { /* 没有正文 */ }
  if (!resp.ok) {
    const detail = data && typeof data.detail === "string" ? data.detail : "请求失败（" + resp.status + "）";
    if (resp.status === 401) showLogin(detail);
    throw new ApiError(resp.status, detail);
  }
  return data;
}

// 把文字里的 http(s) 链接变成可点击的 <a>，其余原样当文字。
function setText(el, text) {
  el.textContent = "";
  const parts = String(text).split(/(https?:\/\/[^\s<>"'）)】]+)/g);
  for (const part of parts) {
    if (/^https?:\/\//.test(part)) {
      try {
        const u = new URL(part);
        if (u.protocol === "http:" || u.protocol === "https:") {
          const a = document.createElement("a");
          a.href = u.href; a.textContent = part; a.target = "_blank"; a.rel = "noopener noreferrer";
          el.appendChild(a);
          continue;
        }
      } catch (_) { /* 不是合法网址：当文字 */ }
    }
    el.appendChild(document.createTextNode(part));
  }
}

// ---------------------------------------------------------------- 登录与标签页
function showLogin(msg) {
  $("#login").hidden = false;
  document.querySelectorAll(".tab").forEach((s) => { s.hidden = true; });
  $("#tabs").hidden = true;
  $("#logout").hidden = true;
  if (msg) toast(msg);
}

function showApp() {
  $("#login").hidden = true;
  $("#tabs").hidden = false;
  $("#logout").hidden = false;
  openTab(document.querySelector("#tabs .active").dataset.tab);
}

function openTab(name) {
  document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab").forEach((s) => { s.hidden = s.id !== name; });
  if (name === "overview") loadStatus();
  if (name === "settings") loadSettings();
}

$("#tabs").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-tab]");
  if (b) openTab(b.dataset.tab);
});
$("#logout").addEventListener("click", () => { localStorage.removeItem(KEY); showLogin(); });
$("#login-form").addEventListener("submit", (e) => {
  e.preventDefault();
  localStorage.setItem(KEY, $("#token").value.trim());
  $("#token").value = "";
  showApp();
});

// ---------------------------------------------------------------- 概览
function card(title, value, cls, sub) {
  const c = document.createElement("div");
  c.className = "card";
  const h = document.createElement("h3"); h.textContent = title;
  const v = document.createElement("div"); v.className = "v " + (cls || ""); v.textContent = value;
  c.append(h, v);
  if (sub) { const s = document.createElement("div"); s.className = "hint"; s.textContent = sub; c.appendChild(s); }
  return c;
}

async function loadStatus() {
  const box = $("#status");
  try {
    const s = await api("/status");
    box.textContent = "";
    const h = s.push.health;
    box.append(
      card("微信桥接", s.bridge.alive ? "运行中" : "没有运行", s.bridge.alive ? "ok" : "bad"),
      card("推送", !h ? "还没推送过" : h.ok ? "正常" : "失败，需要你回复一条消息", !h ? "" : h.ok ? "ok" : "bad",
        h && !h.ok && h.error ? h.error : (h ? "最近一次：" + h.at.replace("T", " ").slice(0, 16) + " UTC" : "")),
      card("会话凭证", s.push.ctx_age_h == null ? "没有记录" : "已用 " + s.push.ctx_age_h + " 小时",
        s.push.ctx_age_h != null && s.push.ctx_age_h >= 20 ? "warn" : "", "约 24 小时失效；在微信里给 ClawBot 发任意一个字即可续期"),
      card("下一次播报", s.brief.enabled ? (s.brief.next ? s.brief.next.replace("T", " ") : "没有设置时间点") : "独立播报未开启",
        s.brief.enabled ? "" : "warn", s.brief.times.length + " 个时间点 / 天"),
      card("提问功能", s.llm_ready ? "可用" : "未配置大模型", s.llm_ready ? "ok" : "warn",
        s.llm_ready ? "" : "在 .env 里设置 LLM_PROVIDERS"),
    );
  } catch (e) {
    box.textContent = e.message;
  }
}

$("#btn-preview").addEventListener("click", async (e) => {
  const btn = e.currentTarget, out = $("#preview");
  btn.disabled = true; out.hidden = false; out.textContent = "正在取数据……";
  try { setText(out, (await api("/brief/preview")).text); }
  catch (err) { out.textContent = err.message; }
  finally { btn.disabled = false; }
});

$("#btn-send").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    const r = await api("/brief/send", { method: "POST" });
    toast(r.duplicate ? "刚发过一份相同的，已合并" : "已加入发送队列，几秒内到微信");
  } catch (err) { toast(err.message); }
  finally { btn.disabled = false; }
});

// ---------------------------------------------------------------- 订阅设置
let settingsData = null;
const LIST_FIELDS = ["extra_cities", "news_topics", "news_block", "brief_times"];
const TEXT_FIELDS = ["city", "news_count", "move_alert_pct", "risk_level", "answer_style",
  "alert_enabled", "alert_min_score", "alert_daily_max"];

$("#btn-alerts").addEventListener("click", async (e) => {
  const btn = e.currentTarget, out = $("#alerts-out");
  btn.disabled = true; out.hidden = false; out.textContent = "正在取新闻并打分……";
  try {
    const r = await api("/alerts/preview");
    const lines = r.items.map((i) => {
      const s = i.score;
      return (i.will_push ? "★ 会推 " : "· ") + s.total + " 分（AI " + s.ai + " 重要 " + s.importance +
        " 关注 " + s.attention + " 时效 " + s.freshness + "）\n  " + i.title + "（" + i.source + "）";
    });
    out.textContent = "分数线 " + r.min_score + "\n\n" + (lines.join("\n") || "最近 6 小时没有新闻");
  } catch (err) { out.textContent = err.message; }
  finally { btn.disabled = false; }
});

function checkbox(name, checked, onchange) {
  const label = document.createElement("label");
  const input = document.createElement("input");
  input.type = "checkbox"; input.checked = checked;
  if (onchange) input.addEventListener("change", () => onchange(input));
  label.append(input, document.createTextNode(" " + name));
  return label;
}

async function loadSettings() {
  try { settingsData = await api("/settings"); } catch (e) { toast(e.message); return; }
  const p = settingsData.prefs, f = $("#settings-form");
  for (const k of TEXT_FIELDS) f.elements[k].value = p[k] ?? "";
  for (const k of LIST_FIELDS) f.elements[k].value = (p[k] || []).join(", ");
  if (!(p.brief_times || []).length) f.elements.brief_times.placeholder = "默认：" + settingsData.default_times.join(", ");

  const src = $("#sources"); src.textContent = "";
  for (const s of settingsData.sources) {
    src.appendChild(checkbox(s.name, s.enabled, async (input) => {
      try { await api("/sources/" + encodeURIComponent(s.id), { method: "PUT", body: { enabled: input.checked } }); }
      catch (e) { input.checked = !input.checked; toast(e.message); }
    }));
  }

  const chosen = new Set(p.finance_watchlist && p.finance_watchlist.length ? p.finance_watchlist : settingsData.default_watchlist);
  const sym = $("#symbols"); sym.textContent = "";
  for (const s of settingsData.symbols) {
    const c = checkbox(s.name, chosen.has(s.name));
    c.firstChild.dataset.name = s.name;
    sym.appendChild(c);
  }
}

document.querySelectorAll("[data-preset]").forEach((b) => b.addEventListener("click", () => {
  const f = $("#settings-form");
  f.elements.brief_times.value = b.dataset.preset === "hourly"
    ? Array.from({ length: 17 }, (_, i) => String(i + 7).padStart(2, "0") + ":30").join(", ")
    : "07:30, 12:30, 21:30";
}));

async function savePref(key, value) {
  const empty = value === "" || (Array.isArray(value) && value.length === 0);
  await api("/settings/" + key, { method: "PUT", body: empty ? { op: "delete" } : { value } });
}

$("#settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.currentTarget, saved = $("#saved");
  saved.textContent = "保存中……";
  const p = settingsData.prefs;
  const jobs = [];
  for (const k of TEXT_FIELDS) {
    const v = f.elements[k].value.trim();
    if (v !== String(p[k] ?? "")) jobs.push([k, v]);
  }
  for (const k of LIST_FIELDS) {
    const v = f.elements[k].value.trim();
    if (v !== (p[k] || []).join(", ")) jobs.push([k, v]);
  }
  const names = Array.from(document.querySelectorAll("#symbols input:checked")).map((i) => i.dataset.name);
  const before = p.finance_watchlist && p.finance_watchlist.length ? p.finance_watchlist : settingsData.default_watchlist;
  if (names.join("|") !== before.join("|")) jobs.push(["finance_watchlist", names]);
  const failed = [];
  for (const [k, v] of jobs) {
    try { await savePref(k, v); } catch (err) { failed.push(k + "：" + err.message); }
  }
  saved.textContent = failed.length ? "有 " + failed.length + " 项没保存：" + failed.join("；") : (jobs.length ? "已保存，下一次播报生效" : "没有改动");
  if (!failed.length) loadSettings();
});

// ---------------------------------------------------------------- 提问
function addMsg(cls, text) {
  const m = document.createElement("div");
  m.className = "msg " + cls;
  setText(m, text);
  $("#chat").appendChild(m);
  m.scrollIntoView({ block: "end", behavior: "smooth" });
  return m;
}

document.querySelectorAll("#ask .presets button").forEach((b) => b.addEventListener("click", () => {
  $("#question").value = b.dataset.q;
  $("#question").focus();
}));

$("#ask-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const q = $("#question").value.trim();
  if (!q) return;
  const btn = $("#ask-btn");
  btn.disabled = true;
  addMsg("me", q);
  $("#question").value = "";
  const wait = addMsg("bot", "思考中……");
  try {
    const r = await api("/ask", { method: "POST", body: { question: q, deep: $("#deep").checked } });
    wait.remove();
    addMsg("bot", r.answer);
  } catch (err) {
    wait.remove();
    addMsg("bot err", err.message);
  } finally { btn.disabled = false; }
});

// ---------------------------------------------------------------- 启动
if (localStorage.getItem(KEY)) showApp(); else showLogin();
