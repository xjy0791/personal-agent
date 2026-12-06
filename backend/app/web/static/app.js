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

let ME = null;

async function showApp() {
  try { ME = (await api("/status")).me; } catch (_) { return; }  // 401 时 api() 已经回到登录页
  $("#login").hidden = true;
  $("#tabs").hidden = false;
  $("#logout").hidden = false;
  $("#tab-users").hidden = !ME.is_admin;
  $("#who").textContent = ME.name + (ME.is_admin ? "（管理员）" : "");
  openTab(document.querySelector("#tabs .active").dataset.tab);
}

function openTab(name) {
  document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab").forEach((s) => { s.hidden = s.id !== name; });
  if (name === "overview") loadStatus();
  if (name === "settings") loadSettings();
  if (name === "users") loadUsers();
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
    const wechat = s.me.is_admin ? [
      card("微信桥接", s.bridge.alive ? "运行中" : "没有运行", s.bridge.alive ? "ok" : "bad"),
      card("推送", !h ? "还没推送过" : h.ok ? "正常" : "失败，需要你回复一条消息", !h ? "" : h.ok ? "ok" : "bad",
        h && !h.ok && h.error ? h.error : (h ? "最近一次：" + h.at.replace("T", " ").slice(0, 16) + " UTC" : "")),
      card("会话凭证", s.push.ctx_age_h == null ? "没有记录" : "已用 " + s.push.ctx_age_h + " 小时",
        s.push.ctx_age_h != null && s.push.ctx_age_h >= 20 ? "warn" : "", "约 24 小时失效；在微信里给 ClawBot 发任意一个字即可续期"),
    ] : [
      card("推送渠道", s.me.channel === "wecom_webhook" ? "企业微信群机器人" : "还没设置",
        s.me.channel === "wecom_webhook" ? "ok" : "warn",
        s.me.channel === "wecom_webhook" ? "地址 " + s.me.target_hint : "到“订阅设置”里填机器人地址"),
    ];
    box.append(
      ...wechat,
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
  $("#channel-box").hidden = false;
  $("#btn-channel-wechat").hidden = !(ME && ME.is_admin);
  f.elements.channel_target.value = "";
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
    ? Array.from({ length: 17 }, (_, i) => String(i + 7).padStart(2, "0") + ":00").join(", ")
    : "07:00, 12:00, 21:00";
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

$("#btn-channel-wechat").addEventListener("click", async () => {
  const state = $("#channel-state");
  try {
    await api("/me/channel", { method: "PUT", body: { channel: "clawbot", target: "" } });
    state.textContent = "已改回微信 ClawBot";
  } catch (err) { state.textContent = err.message; }
});

// ---------------------------------------------------------------- 推送渠道
$("#btn-channel").addEventListener("click", async (e) => {
  const btn = e.currentTarget, state = $("#channel-state");
  const target = $("#settings-form").elements.channel_target.value.trim();
  btn.disabled = true; state.textContent = "保存中……";
  try {
    if (target) await api("/me/channel", { method: "PUT", body: { channel: "wecom_webhook", target } });
    await api("/me/test", { method: "POST" });
    state.textContent = "已保存，测试消息已发出，去企业微信群里看看";
    $("#settings-form").elements.channel_target.value = "";
  } catch (err) { state.textContent = err.message; }
  finally { btn.disabled = false; }
});

// ---------------------------------------------------------------- 用户管理（管理员）
function button(text, onclick) {
  const b = document.createElement("button");
  b.type = "button"; b.textContent = text;
  b.addEventListener("click", onclick);
  return b;
}

function showToken(user, token) {
  const out = $("#new-token");
  out.hidden = false;
  out.textContent = "用户：" + user + "\n令牌（只显示这一次，请马上发给对方）：\n" + token +
    "\n对方打开本页面，输入这个令牌就能进入自己的设置。";
}

async function loadUsers() {
  const box = $("#user-list");
  try {
    const r = await api("/users");
    box.textContent = "";
    for (const u of r.users) {
      const row = document.createElement("div");
      row.className = "row";
      const info = document.createElement("span");
      info.textContent = u.name + (u.is_admin ? "（管理员，微信 ClawBot）" :
        "　渠道：" + (u.channel === "wecom_webhook" ? "企业微信群机器人 " + u.target_hint : "未设置"));
      row.appendChild(info);
      if (!u.is_admin) {
        row.appendChild(checkbox("启用", u.enabled, async (input) => {
          try { await api("/users/" + u.user_id, { method: "PUT", body: { enabled: input.checked } }); }
          catch (e) { input.checked = !input.checked; toast(e.message); }
        }));
        row.appendChild(button("重置令牌", async () => {
          try { showToken(u.name, (await api("/users/" + u.user_id + "/token", { method: "POST" })).token); }
          catch (e) { toast(e.message); }
        }));
        row.appendChild(button("删除", async () => {
          if (!confirm("删除 " + u.name + "？他的设置和记忆会一起删掉，不能恢复。")) return;
          try { await api("/users/" + u.user_id, { method: "DELETE" }); loadUsers(); }
          catch (e) { toast(e.message); }
        }));
      }
      box.appendChild(row);
    }
  } catch (e) { box.textContent = e.message; }
}

$("#user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.currentTarget;
  const target = f.elements.target.value.trim();
  try {
    const r = await api("/users", { method: "POST",
      body: { name: f.elements.name.value.trim(), channel: target ? "wecom_webhook" : "none", target } });
    showToken(r.user.name, r.token);
    f.reset();
    loadUsers();
  } catch (err) { toast(err.message); }
});

// ---------------------------------------------------------------- 启动
if (localStorage.getItem(KEY)) showApp(); else showLogin();
